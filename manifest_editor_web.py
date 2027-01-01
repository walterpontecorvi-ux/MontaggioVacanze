#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Manifest Studio - Web App locale per MontaggioVacanze.

- gestione progetti (.json), nuovo progetto, ri-analisi, browser cartelle sul server
- griglia visuale con filtri, inclusione/esclusione, modifica inline di localita' e durata
- lightbox con editor foto non distruttivo stile Shotwell (anteprima server-side con gli stessi
  parametri letti da montaggio_vacanze.py)
- runner di analisi / anteprima 720p / render finale (1080p, 2K, 4K, YouTube) con log in streaming e player HTML5 (HTTP Range)

Solo standard library (http.server.ThreadingHTTPServer) + Pillow/pillow-heif/cv2/numpy/imageio-ffmpeg.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import mimetypes
import os
import platform
import re
import shutil
import signal
import string
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import montaggio_vacanze as mv  # noqa: E402

APP_TITLE = "MontaggioVacanze & Manifest Studio"
MV_SCRIPT = SCRIPT_DIR / "montaggio_vacanze.py"
THUMB_DIR = mv.CACHE_ROOT / "web_thumbs_v3"
DEFAULT_PORT = 8090
LANG_DIR = SCRIPT_DIR / "lingue"  # cataloghi <codice>.json; l'italiano e' la lingua dei testi nel codice
SOURCE_LANG, FALLBACK_LANG = "it", "en"


# =============================================================================
#  Utility
# =============================================================================
_MAP_GEO: Dict[str, Any] = {}
_MAP_LOCK = threading.Lock()


def map_point(name: str, lat: Any, lon: Any) -> Optional[Dict[str, Any]]:
    """Punto di una mappa {name, lat, lon} dai parametri della richiesta (None se le coordinate non sono valide)."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= la <= 90 and -180 <= lo <= 180):
        return None
    return {"name": str(name or "")[:80], "lat": la, "lon": lo}


def render_map_preview(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]], title: str = "", width: int = 640,
                       offline: bool = False) -> bytes:
    """JPEG dell'ultimo fotogramma della clip mappa (stesso disegno del video), per l'anteprima nella web app."""
    if a is None and b is None:
        raise ValueError("Mappa senza luoghi: scegli partenza e/o arrivo")
    W = max(320, min(1920, int(width)))
    W -= W % 2
    H = W * 9 // 16
    H -= H % 2
    a, b = a or b, b or a
    e = mv.TimelineEntry(id="preview", kind="map", duration=mv.MAP_DUR, map_from=a, map_to=b, map_manual=True,
                         location_name=title or "", distance_km=0.0)
    with _MAP_LOCK:
        if "geo" not in _MAP_GEO:
            try:
                _MAP_GEO["geo"] = mv.LocalItalianGeoDB(offline=True, auto_download=False)
            except Exception:
                _MAP_GEO["geo"] = None
        seg = mv.MapSegment(e, W, H, _MAP_GEO["geo"], offline)
        frame = seg.frame(seg.duration)
    buf = io.BytesIO()
    Image.fromarray(frame).save(buf, "JPEG", quality=85)
    return buf.getvalue()


# Preferenze di questo PC: condivise con la CLI (radici media), vedi montaggio_vacanze.settings_path
settings_path = mv.settings_path
load_settings = mv.load_settings
save_settings = mv.save_settings


IN_PLACE_MODES = ("analyze", "reanalyze", "refresh")  # job che riscrivono il progetto aperto


def is_project_file(p: Path) -> Optional[Dict[str, Any]]:
    """Ritorna il contenuto se il .json e' un progetto MontaggioVacanze, altrimenti None."""
    try:
        if p.stat().st_size > 200 * 1024 * 1024:
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(d, dict) or ("entries" not in d and d.get("app") != mv.APP_NAME):
        return None
    return d


def human_mb(n: int) -> str:
    return f"{n / 1e6:.1f}"


def next_free_variant(path: Path) -> Path:
    """file.mp4 -> file_v2.mp4 (o _v3, ...) non esistente."""
    stem = re.sub(r"_v\d+$", "", path.stem)
    for i in range(2, 1000):
        cand = path.with_name(f"{stem}_v{i}{path.suffix}")
        if not cand.exists():
            return cand
    return path.with_name(f"{stem}_{int(time.time())}{path.suffix}")


def user_dir(*names: str) -> Optional[Path]:
    """Cartella utente localizzata (XDG su Linux, nomi inglesi/italiani altrove)."""
    home = Path.home()
    xdg_key = {"Desktop": "DESKTOP", "Downloads": "DOWNLOAD", "Videos": "VIDEOS", "Pictures": "PICTURES"}.get(names[0])
    if xdg_key and shutil.which("xdg-user-dir"):
        try:
            out = subprocess.run(["xdg-user-dir", xdg_key], capture_output=True, text=True, timeout=2).stdout.strip()
            if out and Path(out).is_dir() and Path(out) != home:
                return Path(out)
        except Exception:
            pass
    for n in names:
        p = home / n
        if p.is_dir():
            return p
    return None


def quick_counts(path: Path, max_entries: int = 6000, max_depth: int = 4, budget_s: float = 0.6) -> Dict[str, int]:
    """Conteggio rapido (limitato) di media / mp3 / mp4 sotto una cartella. media_here/raw_here: solo nella cartella,
    media_sub/raw_sub: nelle sottocartelle (RAW contati a parte, non inclusi in media)."""
    counts = {"media": 0, "mp3": 0, "mp4": 0, "truncated": 0, "media_here": 0, "media_sub": 0, "raw_here": 0,
              "raw_sub": 0, "subdirs": 0}
    t0 = time.time()
    seen = 0
    stack: List[Tuple[Path, int]] = [(path, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                for de in it:
                    if de.name.startswith("."):
                        continue
                    seen += 1
                    if seen > max_entries or time.time() - t0 > budget_s:
                        counts["truncated"] = 1
                        return counts
                    try:
                        if de.is_dir(follow_symlinks=False):
                            if depth == 0:
                                counts["subdirs"] += 1
                            if depth < max_depth:
                                stack.append((Path(de.path), depth + 1))
                            continue
                    except OSError:
                        continue
                    ext = os.path.splitext(de.name)[1].lower()
                    if ext in mv.PHOTO_EXTS or ext in mv.VIDEO_EXTS:
                        counts["media"] += 1
                        counts["media_here" if depth == 0 else "media_sub"] += 1
                    elif ext in mv.RAW_EXTS:
                        counts["raw_here" if depth == 0 else "raw_sub"] += 1
                    if ext == ".mp3":
                        counts["mp3"] += 1
                    if ext == ".mp4":
                        counts["mp4"] += 1
        except OSError:
            continue
    return counts


def is_desktop_session() -> bool:
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return sys.platform in ("darwin", "win32")


# =============================================================================
#  Lingua dell'interfaccia
# =============================================================================
def available_languages() -> List[str]:
    return [SOURCE_LANG] + sorted(p.stem.lower() for p in LANG_DIR.glob("*.json") if p.stem.lower() != SOURCE_LANG)


def pick_language(accept: Optional[str], available: Optional[List[str]] = None) -> str:
    """Lingua dell'interfaccia dall'header Accept-Language: la prima preferita tra quelle disponibili, altrimenti
    inglese. Senza header (curl, script) resta l'italiano."""
    avail = available_languages() if available is None else available
    prefs: List[Tuple[float, str]] = []
    for part in (accept or "").split(","):
        tag, _, params = part.strip().partition(";")
        m = re.search(r"q\s*=\s*([\d.]+)", params)
        try:
            q = float(m.group(1)) if m else 1.0
        except ValueError:
            q = 0.0
        code = tag.strip().lower().split("-")[0]
        if code and code != "*" and q > 0:
            prefs.append((q, code))
    for _q, code in sorted(prefs, key=lambda x: -x[0]):  # ordinamento stabile: a parita' di q vale l'ordine
        if code in avail:
            return code
    return FALLBACK_LANG if prefs and FALLBACK_LANG in avail else SOURCE_LANG


def load_catalog(lang: str) -> Dict[str, Dict[str, str]]:
    """Catalogo {"ui": testi dell'interfaccia, "data": testi italiani salvati nei progetti o inviati dal server}."""
    cat: Dict[str, Any] = {}
    if lang != SOURCE_LANG:
        try:
            cat = json.loads((LANG_DIR / f"{lang}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            sys.stderr.write(f"[avviso] catalogo lingua '{lang}' non leggibile: {e}\n")
    return {"ui": cat.get("ui") or {}, "data": cat.get("data") or {}}


# =============================================================================
#  Job runner (analisi / anteprima / render) in sottoprocesso
# =============================================================================
class JobManager:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.reset()

    def reset(self) -> None:
        self.mode = ""
        self.name = ""
        self.status = "idle"
        self.lines: List[str] = []
        self.progress = 0.0
        self.stage = ""
        self.eta = ""
        self.output = ""
        self.result: Dict[str, int] = {}  # riepilogo di "Aggiorna lista" e "Ri-analizza"
        self.returncode: Optional[int] = None
        self.started = 0.0
        self.ended = 0.0

    def snapshot(self, since: int = 0) -> Dict[str, Any]:
        with self.lock:
            return {"mode": self.mode, "name": self.name, "status": self.status, "progress": round(self.progress, 1),
                    "stage": self.stage, "eta": self.eta, "output": self.output, "returncode": self.returncode, "result": self.result,
                    "lines": self.lines[since:], "next": len(self.lines),
                    "elapsed": round((self.ended or time.time()) - self.started, 1) if self.started else 0,
                    "output_exists": bool(self.output) and Path(self.output).exists()}

    def rewriting(self, name: str) -> bool:
        """True mentre un job sta per riscrivere quel progetto: un salvataggio adesso andrebbe perso."""
        with self.lock:
            return self.status == "running" and self.mode in IN_PLACE_MODES and self.name == name

    def start(self, mode: str, name: str, cmd: List[str], output: str = "") -> None:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise RuntimeError("Un'elaborazione e' gia' in corso")
            self.reset()
            self.mode, self.name, self.status, self.started = mode, name, "running", time.time()
            self.output = output
            self.lines.append("$ " + " ".join(cmd))
        env = dict(os.environ, PYTHONUNBUFFERED="1", MV_PROGRESS_FINE="1", PYTHONIOENCODING="utf-8")
        kw: Dict[str, Any] = {}
        if os.name == "nt":
            kw["creationflags"] = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True
        self.proc = subprocess.Popen(cmd, cwd=str(self.workdir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env=env, text=True, encoding="utf-8", errors="replace", bufsize=1, **kw)
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            with self.lock:
                m = re.match(r"\[PROGRESS\]\s+(.+?)\s+([\d.]+)%(?:\s+ETA\s+(\S+))?", line)
                if m:
                    self.stage, self.progress, self.eta = m.group(1), float(m.group(2)), m.group(3) or ""
                    continue
                m = re.match(r"\[OUTPUT\]\s+(.+)$", line)
                if m:
                    self.output = m.group(1).strip()
                m = re.match(r"\[REFRESH\]\s+(\{.*\})$", line)
                if m:
                    self.result = json.loads(m.group(1))
                    continue
                self.lines.append(line)
                if len(self.lines) > 5000:
                    self.lines = self.lines[-4000:]
        rc = proc.wait()
        with self.lock:
            self.returncode = rc
            self.ended = time.time()
            if self.status == "cancelled":
                self.lines.append("■ Annullato dall'utente")
            elif rc == 0:
                self.status, self.progress = "done", 100.0
                self.lines.append("✓ Completato")
            else:
                self.status = "error"
                self.lines.append(f"✕ Terminato con codice {rc}")

    def cancel(self) -> bool:
        with self.lock:
            p = self.proc
            if p is None or p.poll() is not None:
                return False
            self.status = "cancelled"
        try:
            if os.name == "nt":
                p.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
                time.sleep(0.5)
                p.kill()
            else:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        return True


def cli_flags_from_options(opts: Dict[str, Any]) -> List[str]:
    f: List[str] = []

    def num(key: str, flag: str) -> None:
        if opts.get(key) not in (None, ""):
            f.extend([flag, str(opts[key])])

    num("min_photo_dur", "--min-photo-dur")
    num("max_photo_dur", "--max-photo-dur")
    num("max_video_dur", "--max-video-dur")
    num("map_min_items", "--map-min-items")
    num("map_min_km", "--map-min-km")
    num("vertical_crop", "--vertical-crop")
    num("duck_level", "--duck-level")
    num("infer_location_min", "--infer-location-min")
    num("infer_location_other_min", "--infer-location-other-min")
    if opts.get("name_match") in ("strict", "loose", "off"):
        f.extend(["--name-match", opts["name_match"]])
    if opts.get("place_detail") in ("localita", "quartiere", "citta", "paese"):
        f.extend(["--place-detail", opts["place_detail"]])
    if opts.get("video_sharpness") in mv.VIDEO_SHARPNESS:
        f.extend(["--video-sharpness", opts["video_sharpness"]])
    if opts.get("output_format") in mv.OUTPUT_FORMATS:
        f.extend(["--format", opts["output_format"]])
    if opts.get("vertical_bg") in ("dark", "blur", "black"):
        f.extend(["--vertical-bg", opts["vertical_bg"]])
    for key, flag in (("highlights", "--no-highlights"), ("straighten", "--no-straighten"), ("fix_anomalies", "--no-fix-anomalies"),
                      ("map", "--no-map"), ("trim_silence", "--no-trim-silence"), ("beat_sync", "--no-beat-sync"),
                      ("chapters", "--no-chapters"), ("video_audio", "--no-video-audio")):
        if key in opts and not opts[key]:
            f.append(flag)
    if "recursive" in opts and not opts["recursive"]:
        f.append("--no-recursive")
    for key, flag in (("keep_duplicates", "--keep-duplicates"), ("offline", "--offline"), ("cpu", "--cpu"),
                      ("include_raw", "--include-raw")):
        if opts.get(key):
            f.append(flag)
    return f


def count_in_video(ents: List[Dict[str, Any]], flt: Optional[Dict[str, Any]]) -> int:
    """Elementi che finiscono nel video: inclusi e non scartati dal filtro media."""
    active = mv.media_filter_active(flt)
    f = {**mv.normalize_media_filter(flt), "_norm": True} if active else None
    n = 0
    for d in ents:
        if not isinstance(d, dict) or not d.get("include"):
            continue
        if f is not None:
            ns = argparse.Namespace(kind=d.get("kind", "photo"), filter_override=bool(d.get("filter_override")), timestamp=d.get("timestamp"),
                                    rel_path=d.get("rel_path", ""), device=d.get("device", ""))
            if mv.media_filter_reason(ns, f):
                continue
        n += 1
    return n


# =============================================================================
#  Miniature e anteprime
# =============================================================================
class ThumbService:
    def __init__(self):
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        self.mem: "OrderedDict[Tuple[str, int, float], np.ndarray]" = OrderedDict()
        self.lock = threading.Lock()

    def _key(self, path: Path, size: int, extra: str = "") -> Path:
        st = path.stat()
        h = hashlib.sha1(f"{path}|{st.st_mtime}|{st.st_size}|{size}|{extra}".encode()).hexdigest()
        return THUMB_DIR / f"{h}.jpg"

    def base_image(self, path: Path, size: int) -> np.ndarray:
        key = (str(path), size, path.stat().st_mtime)  # un file modificato fuori dal programma va riletto
        with self.lock:
            if key in self.mem:
                self.mem.move_to_end(key)
                return self.mem[key]
        img = mv.load_image_rgb(path, max_side=size)
        with self.lock:
            self.mem[key] = img
            while len(self.mem) > 12:
                self.mem.popitem(last=False)
        return img

    @staticmethod
    def encode_jpeg(img: np.ndarray, quality: int = 85) -> bytes:
        buf = io.BytesIO()
        Image.fromarray(img).save(buf, "JPEG", quality=quality)
        return buf.getvalue()

    def photo(self, path: Path, size: int, edits: Optional[Dict[str, Any]]) -> bytes:
        if edits is None:
            cache = self._key(path, size, "plain")
            if cache.exists():
                return cache.read_bytes()
            data = self.encode_jpeg(self.base_image(path, size))
            try:
                cache.write_bytes(data)
            except OSError:
                pass
            return data
        img = self.base_image(path, size)
        out, _fc, _fb = mv.apply_photo_edits_and_enhance(img, edits, None, None, is_v1=bool(edits.get("is_v1")))
        return self.encode_jpeg(out, 88)

    def video(self, path: Path, size: int, t: float = 0.5, rotate: int = 0) -> bytes:
        cache = self._key(path, size, f"video709-{t:.1f}" + (f"r{rotate}" if rotate else ""))
        if cache.exists():
            return cache.read_bytes()
        vf = f"{mv.SAR_FILTER},scale='if(gt(iw,ih),{size},-2)':'if(gt(iw,ih),-2,{size})'"
        if rotate:
            vf += "," + mv.ROTATE_FILTERS[rotate]
        # il JPEG vuole la matrice BT.601 a livelli pieni
        vf = ",".join([vf] + mv.video_convert_filters(mv.video_color(path)) + ["scale=out_color_matrix=smpte170m:out_range=pc", "format=yuvj420p"])
        data = b""
        for tt in (t, 0.0):
            res = mv.run_ffmpeg(["-loglevel", "error", "-ss", f"{tt:.2f}", "-i", str(path), "-frames:v", "1", "-vf", vf,
                                 "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-"], timeout=60)
            if res.returncode == 0 and res.stdout:
                data = res.stdout
                break
        if not data:
            img = np.full((size * 9 // 16, size, 3), 40, np.uint8)
            data = self.encode_jpeg(img)
        else:
            try:
                cache.write_bytes(data)
            except OSError:
                pass
        return data


def parse_edits(q: Dict[str, List[str]]) -> Optional[Dict[str, Any]]:
    """Parametri editor dalla query string (stessi nomi dei campi del manifest)."""
    if q.get("orig", ["0"])[0] == "1":
        return {"rotate_deg": 0, "straighten_deg": 0.0, "adj_auto": False, "is_v1": True}
    keys = set(mv.EDIT_FIELDS) | {"is_v1"}
    if not any(k in q for k in keys):
        return None
    e: Dict[str, Any] = {}
    for k in mv.EDIT_FIELDS:
        if k not in q:
            continue
        v = q[k][0]
        if k == "adj_auto":
            e[k] = True if v == "true" else (False if v == "false" else None)
        elif k == "crop_rect":
            e[k] = mv.normalize_crop_rect(v)
        elif k == "rotate_deg":
            try:
                e[k] = int(float(v)) % 360
            except ValueError:
                e[k] = 0
        else:
            try:
                e[k] = float(v)
            except ValueError:
                e[k] = 0.0
    e["is_v1"] = q.get("is_v1", ["0"])[0] in ("1", "true")
    if q.get("nocrop", ["0"])[0] == "1":  # anteprima per lo strumento Ritaglia: foto intera
        e["crop_rect"] = None
    if "adj_auto" not in e:
        e["adj_auto"] = None
    return e


# =============================================================================
#  Handler HTTP
# =============================================================================
class ManifestHandler(BaseHTTPRequestHandler):
    server_version = "ManifestStudio/" + mv.APP_VERSION
    workdir: Path = Path.cwd()
    jobs: Optional[JobManager] = None
    thumbs: Optional[ThumbService] = None
    python_exe: str = sys.executable
    quiet: bool = True
    remember: bool = False  # salva la cartella progetti scelta nelle preferenze

    # ---- helpers -----------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if not self.quiet:
            sys.stderr.write("[web] " + (fmt % args) + "\n")

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def _err(self, msg: str, code: int = 400) -> None:
        self._json({"ok": False, "error": msg}, code)

    def _body(self) -> Dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        return json.loads(raw.decode("utf-8"))

    def _manifest_path(self, name: str) -> Path:
        name = Path(str(name or "")).name
        if not name.lower().endswith(".json"):
            name += ".json"
        if not re.match(r"^[\w\-. ()àèéìòù]+\.json$", name, re.IGNORECASE):
            raise ValueError("Nome progetto non valido")
        return self.workdir / name

    # ---- routing -----------------------------------------------------------
    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        routes = {"/": self.page_index, "/index.html": self.page_index, "/api/manifests": self.api_manifests,
                  "/api/manifest": self.api_manifest_get, "/api/browse": self.api_browse, "/api/check-output": self.api_check_output,
                  "/api/mp3-duration": self.api_mp3_duration, "/api/thumb": self.api_thumb, "/api/video": self.api_video,
                  "/api/job": self.api_job, "/api/info": self.api_info, "/api/camera": self.api_camera, "/api/faces": self.api_faces,
                  "/api/map-preview": self.api_map_preview,
                  "/api/workdir": self.api_workdir_get, "/api/media-roots": self.api_media_roots_get}
        fn = routes.get(u.path)
        if fn is None:
            return self._err("Non trovato", 404)
        try:
            fn(q)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except FileNotFoundError as e:
            self._err(f"File non trovato: {e}", 404)
        except Exception as e:  # pragma: no cover - errore inatteso
            self._err(f"{type(e).__name__}: {e}", 500)

    def do_POST(self) -> None:  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        routes = {"/api/manifest": self.api_manifest_post, "/api/new-project": self.api_new_project, "/api/run": self.api_run,
                  "/api/cancel": self.api_cancel, "/api/workdir": self.api_workdir_post,
                  "/api/open-project": self.api_open_project, "/api/mkdir": self.api_mkdir,
                  "/api/media-roots": self.api_media_roots_post, "/api/migrate": self.api_migrate}
        fn = routes.get(u.path)
        if fn is None:
            return self._err("Non trovato", 404)
        try:
            fn(self._body())
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, RuntimeError) as e:
            self._err(str(e), 400)
        except Exception as e:  # pragma: no cover
            self._err(f"{type(e).__name__}: {e}", 500)

    # ---- pagine --------------------------------------------------------------
    def page_index(self, q) -> None:
        want = (q.get("lang", [""])[0] or "").lower()  # ?lang=en forza una lingua, altrimenti decide il browser
        lang = want if want in available_languages() else pick_language(self.headers.get("Accept-Language"))
        i18n = json.dumps({"lang": lang, **load_catalog(lang)}, ensure_ascii=False).replace("<", "\\u003c")
        html = INDEX_HTML.replace("__APP_VERSION__", mv.APP_VERSION).replace("__APP_TITLE__", APP_TITLE)
        html = html.replace('<html lang="it">', f'<html lang="{lang}">', 1).replace("__I18N__", i18n, 1)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", {"Vary": "Accept-Language", "Content-Language": lang})

    def api_info(self, q) -> None:
        self._json({"ok": True, "version": mv.APP_VERSION, "workdir": str(self.workdir), "platform": platform.system(),
                    "raw_ok": mv.RAW_OK,
                    "home": str(Path.home())})

    # ---- progetti --------------------------------------------------------------
    def api_manifests(self, q) -> None:
        items = []
        roots = mv.load_media_roots()
        try:
            files = sorted(self.workdir.glob("*.json"), key=lambda x: -x.stat().st_mtime)
        except OSError:
            files = []
        for p in files:
            d = is_project_file(p)
            if d is None:
                continue
            mv.localize_manifest_dict(d, roots)
            ents = d.get("entries") or []
            out = d.get("output") or ""
            items.append({"name": p.name, "title": d.get("title", ""), "media_dir": d.get("media_dir", ""),
                          "output": out, "output_exists": bool(out) and Path(out).exists(),
                          "entries": len(ents), "included": count_in_video(ents, d.get("media_filter")),
                          "mtime": p.stat().st_mtime})
        legacy = [p.name for p in mv.find_projects(SCRIPT_DIR)] if self.workdir.resolve() != SCRIPT_DIR.resolve() else []
        self._json({"ok": True, "workdir": str(self.workdir), "workdir_exists": self.workdir.is_dir(),
                    "recent": self._recent(), "manifests": items, "code_dir": str(SCRIPT_DIR), "legacy": legacy,
                    "media_roots": mv.load_media_roots(), "output_dir": str(mv.load_output_dir() or "")})

    # ---- cartella progetti scelta dall'utente -------------------------------
    def _recent(self) -> List[str]:
        rec = [r for r in (load_settings().get("recent") or []) if isinstance(r, str)] if self.remember else []
        out = [str(self.workdir)] + [r for r in rec if r != str(self.workdir) and Path(r).is_dir()]
        return out[:8]

    def _set_workdir(self, p: Path) -> Path:
        p = p.expanduser().resolve()
        if not p.is_dir():
            raise ValueError(f"Cartella non trovata: {p}")
        if mv.is_inside_code_dir(p, SCRIPT_DIR):
            raise ValueError(f"{p} e' la cartella del codice dell'app: i progetti vanno in una cartella dati separata "
                             f"(es. {mv.default_projects_dir()})")
        cls = type(self)
        old = str(cls.workdir)
        cls.workdir = p
        if cls.jobs is not None:
            cls.jobs.workdir = p
        if self.remember:
            st = load_settings()
            rec = [str(p), old] + [r for r in (st.get("recent") or []) if isinstance(r, str)]
            rec = [r for i, r in enumerate(rec) if r not in rec[:i]]
            st.update({"workdir": str(p), "recent": rec[:8]})
            save_settings(st)
        return p

    def api_workdir_get(self, q) -> None:
        self._json({"ok": True, "workdir": str(self.workdir), "recent": self._recent()})

    def api_workdir_post(self, body: Dict[str, Any]) -> None:
        raw = str(body.get("path") or "").strip()
        if not raw:
            raise ValueError("Indica una cartella")
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = self.workdir / p
        if body.get("create") and not p.exists():
            p.mkdir(parents=True, exist_ok=True)
        p = self._set_workdir(p)
        self._json({"ok": True, "workdir": str(p), "recent": self._recent()})

    def api_open_project(self, body: Dict[str, Any]) -> None:
        p = Path(str(body.get("path") or "").strip()).expanduser()
        if not p.is_file() or p.suffix.lower() != ".json":
            raise ValueError("Scegli un file di progetto .json")
        if is_project_file(p) is None:
            raise ValueError(f"{p.name} non e' un progetto MontaggioVacanze")
        self._manifest_path(p.name)  # valida il nome
        wd = self._set_workdir(p.parent)
        self._json({"ok": True, "workdir": str(wd), "name": p.name})

    # ---- nuova cartella dal selettore ------------------------------------------
    def api_mkdir(self, body: Dict[str, Any]) -> None:
        parent = Path(str(body.get("parent") or "").strip()).expanduser()
        name = str(body.get("name") or "").strip()
        if not parent.is_absolute() or not parent.is_dir():
            raise ValueError("Cartella di partenza non valida")
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name or len(name) > 200:
            raise ValueError("Nome cartella non valido (niente / \\ e non vuoto)")
        p = parent / name
        if p.exists():
            raise ValueError(f"Esiste gia': {p}")
        try:
            p.mkdir()
        except OSError as e:
            raise ValueError(f"Impossibile creare la cartella: {e.strerror or e}") from e
        self._json({"ok": True, "path": str(p.resolve())})

    # ---- radici media di questo PC ----------------------------------------------
    def api_media_roots_get(self, q) -> None:
        st = mv.normalize_media_roots(load_settings().get("media_roots"))
        eff = mv.load_media_roots()
        out_dir = mv.load_output_dir()
        self._json({"ok": True, "roots": [{"name": k, "path": v, "exists": Path(v).is_dir(), "env": st.get(k) != v}
                                          for k, v in sorted(eff.items())],
                    "output_dir": {"path": str(out_dir or ""), "exists": bool(out_dir) and out_dir.is_dir(),
                                   "env": bool(os.environ.get("MONTAGGIO_OUTPUT_DIR"))},
                    "data_dir": str(mv.default_data_dir()), "code_dir": str(SCRIPT_DIR)})

    def api_media_roots_post(self, body: Dict[str, Any]) -> None:
        rows = body.get("roots") or []
        if not isinstance(rows, list):
            raise ValueError("Formato non valido")
        roots: Dict[str, str] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            name, path = str(r.get("name") or "").strip().upper(), str(r.get("path") or "").strip()
            if not name and not path:
                continue
            if not mv._ROOT_NAME_RE.match(name):
                raise ValueError(f"Nome radice non valido: '{name}' (lettere, numeri, _ e -)")
            if not path or not Path(path).expanduser().is_absolute():
                raise ValueError(f"Percorso non valido per {name}: serve un percorso assoluto")
            roots[name] = str(Path(path).expanduser())
        st = load_settings()
        if "output_dir" in body:
            out_dir = str(body.get("output_dir") or "").strip()
            if out_dir:
                od = Path(out_dir).expanduser()
                if not od.is_absolute() or not od.is_dir():
                    raise ValueError(f"Cartella non trovata: {out_dir}")
                st["output_dir"] = str(od)
            else:
                st.pop("output_dir", None)
        st["media_roots"] = roots
        save_settings(st)
        self.api_media_roots_get({})

    def api_migrate(self, body: Dict[str, Any]) -> None:
        if mv.is_inside_code_dir(self.workdir, SCRIPT_DIR):
            raise ValueError("Scegli prima una cartella progetti fuori dalla cartella del codice")
        res = mv.migrate_projects(SCRIPT_DIR, self.workdir, move_outputs=body.get("outputs", True) is not False)
        self._json({"ok": True, **res})

    def api_manifest_get(self, q) -> None:
        p = self._manifest_path(q.get("name", [""])[0])
        if not p.exists():
            return self._err("Progetto non trovato", 404)
        data = mv.read_manifest_json(p)  # percorsi adattati a questo PC (radici media, media_dir/rel_path)
        if isinstance(data, dict):
            md = str(data.get("media_dir") or "")
            ents = [d for d in data.get("entries") or [] if isinstance(d, dict) and d.get("kind") != "map"]
            missing = sum(1 for d in ents if not Path(str(d.get("path") or "")).exists())
            data["_local"] = {"media_dir_exists": bool(md) and Path(md).is_dir(), "missing": missing, "media": len(ents),
                              "music_dir_exists": (not data.get("music_dir")) or Path(str(data["music_dir"])).exists()}
        self._json(data)

    def api_manifest_post(self, body: Dict[str, Any]) -> None:
        p = self._manifest_path(body.get("name", ""))
        data = body.get("data")
        if not isinstance(data, dict):
            raise ValueError("Dati del manifest mancanti")
        assert self.jobs is not None
        if self.jobs.rewriting(p.name):
            raise ValueError("Il progetto e' in aggiornamento: riprova quando ha finito")
        data.pop("_local", None)
        data.setdefault("app", mv.APP_NAME)
        data.setdefault("version", mv.MANIFEST_VERSION)
        data["saved"] = mv.dt_to_iso(__import__("datetime").datetime.now())
        mv.write_manifest_json(p, data)
        self._json({"ok": True, "name": p.name, "saved": data["saved"]})

    def api_new_project(self, body: Dict[str, Any]) -> None:
        if str(body.get("workdir") or "").strip():
            wd = Path(str(body["workdir"]).strip()).expanduser()
            if not wd.exists():
                wd.mkdir(parents=True, exist_ok=True)
            if wd.resolve() != self.workdir:
                self._set_workdir(wd)
        p = self._manifest_path(body.get("name", ""))
        media = str(body.get("media_dir") or "").strip()
        if not media or not Path(media).expanduser().is_dir():
            raise ValueError("Cartella media non valida")
        if mv.is_inside_code_dir(self.workdir, SCRIPT_DIR):
            raise ValueError("La cartella progetti e' quella del codice dell'app: scegline una separata")
        if p.exists() and not body.get("overwrite"):
            raise ValueError(f"Il progetto {p.name} esiste gia'")
        out = str(body.get("output") or "").strip() or str(self._default_output(p))
        opts = dict(body.get("options") or {})
        for k in ("min_photo_dur", "max_photo_dur", "max_video_dur"):
            if body.get(k) not in (None, ""):
                opts[k] = float(body[k])
        data = {"app": mv.APP_NAME, "version": mv.MANIFEST_VERSION, "media_dir": str(Path(media).expanduser().resolve()),
                "music_dir": str(Path(body["music_dir"]).expanduser().resolve()) if body.get("music_dir") else "",
                "output": str(Path(out).expanduser().resolve()), "title": body.get("title", ""),
                "subtitle": body.get("subtitle", ""), "options": opts, "entries": []}
        mv.write_manifest_json(p, data, backup=False)
        self._start_job("analyze", p, data)
        self._json({"ok": True, "name": p.name})

    # ---- job ---------------------------------------------------------------------
    def _default_output(self, p: Path) -> Path:
        """Video finale del progetto p se non indicato: cartella video di questo PC, altrimenti accanto al progetto."""
        return (mv.load_output_dir() or self.workdir) / (p.stem + ".mp4")

    @staticmethod
    def _prepare_output_dir(out_file: str) -> None:
        """Crea la cartella dell'output, ma non la cartella video predefinita: se manca, il disco o la condivisione
        di rete non e' montata e il video finirebbe sul disco di sistema."""
        parent = Path(out_file).parent
        base = mv.load_output_dir()
        if base and not base.is_dir() and (parent == base or base in parent.parents):
            raise ValueError(f"Cartella video non disponibile: {base}. Controlla che il disco o la condivisione di rete sia montata")
        parent.mkdir(parents=True, exist_ok=True)

    def _start_job(self, mode: str, p: Path, data: Dict[str, Any], output: Optional[str] = None) -> str:
        assert self.jobs is not None
        cmd = [self.python_exe, str(MV_SCRIPT)]
        out = output or data.get("output") or str(self._default_output(p))
        if mode == "analyze":
            cmd += ["--media-dir", data["media_dir"]]
            if data.get("music_dir"):
                cmd += ["--music-dir", data["music_dir"]]
            cmd += ["-o", out, "--title", data.get("title", "")]
            if data.get("subtitle"):
                cmd += ["--subtitle", data["subtitle"]]
            cmd += cli_flags_from_options(data.get("options") or {})
            cmd += ["--dry-run", "--export-manifest", str(p)]
            out_file = ""
        elif mode in ("refresh", "reanalyze"):
            cmd += [f"--{mode}-manifest", str(p)]
            out_file = ""
        elif mode == "new-timeline":  # il progetto p resta com'e': la proposta va in un file nuovo
            dst = mv.versioned_path(p)
            cmd += ["--new-timeline", str(p), "--export-manifest", str(dst)]
            if not data.get("output"):
                cmd += ["-o", str(self._default_output(dst))]
            out_file, p = "", dst
        elif mode in ("preview", "preview360"):
            o = Path(out)
            out_file = str(o.with_name(o.stem + "_preview.mp4"))
            self._prepare_output_dir(out_file)
            cmd += ["--from-manifest", str(p), "--preview", "-o", out_file]
            if mode == "preview360":
                cmd += ["--preview-res", "360"]
        elif mode == "render":
            out_file = str(Path(out).expanduser())
            self._prepare_output_dir(out_file)
            cmd += ["--from-manifest", str(p), "-o", out_file]
        else:
            raise ValueError("Modalita' sconosciuta")
        self.jobs.start(mode, p.name, cmd, out_file)
        return out_file

    def api_run(self, body: Dict[str, Any]) -> None:
        p = self._manifest_path(body.get("name", ""))
        if not p.exists():
            raise ValueError("Progetto non trovato")
        data = mv.read_manifest_json(p)
        mode = body.get("mode", "")
        if mode in ("analyze", "reanalyze"):  # solo un progetto ancora vuoto riceve una timeline: le altre non si toccano
            mode = "reanalyze" if data.get("entries") else "analyze"
        if mode in IN_PLACE_MODES + ("new-timeline",) and not data.get("media_dir"):
            raise ValueError("Il progetto non ha una cartella media")
        out = self._start_job(mode, p, data, body.get("output") or None)
        self._json({"ok": True, "output": out})

    def api_job(self, q) -> None:
        assert self.jobs is not None
        since = int(q.get("since", ["0"])[0] or 0)
        self._json({"ok": True, **self.jobs.snapshot(since)})

    def api_cancel(self, body: Dict[str, Any]) -> None:
        assert self.jobs is not None
        self._json({"ok": True, "cancelled": self.jobs.cancel()})

    # ---- browser cartelle --------------------------------------------------------
    def shortcuts(self) -> List[Dict[str, str]]:
        cands: List[Tuple[str, Optional[Path]]] = [
            ("🏠 Home", Path.home()), ("📂 Progetti", self.workdir), ("🖥 Scrivania", user_dir("Desktop", "Scrivania")),
            ("⬇ Scaricati", user_dir("Downloads", "Scaricati")), ("🎞 Video", user_dir("Videos", "Video", "Movies", "Filmati")),
            ("🖼 Immagini", user_dir("Pictures", "Immagini")), ("💽 /mnt", Path("/mnt")), ("💾 /media", Path("/media")),
        ]
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                d = Path(f"{letter}:\\")
                if d.exists():
                    cands.append((f"💽 {letter}:", d))
        if sys.platform == "darwin":
            cands.append(("💾 /Volumes", Path("/Volumes")))
        out, seen = [], set()
        for label, p in cands:
            if p is not None and p.is_dir() and str(p) not in seen:
                seen.add(str(p))
                out.append({"label": label, "path": str(p)})
        return out

    def api_browse(self, q) -> None:
        kind = q.get("kind", ["media"])[0]
        raw = q.get("path", [""])[0]
        p = Path(raw).expanduser() if raw else self.workdir
        if p.is_file():
            p = p.parent
        while not p.is_dir() and p != p.parent:
            p = p.parent
        p = p.resolve()
        dirs, mp4s, files = [], [], []
        try:
            for de in sorted(os.scandir(p), key=lambda d: d.name.lower()):
                if de.name.startswith("."):
                    continue
                try:
                    if de.is_dir():
                        dirs.append({"name": de.name, "path": de.path})
                    elif kind == "output" and de.name.lower().endswith(".mp4"):
                        mp4s.append({"name": de.name, "path": de.path, "size_mb": human_mb(de.stat().st_size)})
                    elif kind == "mp3" and de.name.lower().endswith(".mp3"):
                        files.append({"name": de.name, "path": de.path})
                    elif kind in ("project", "workdir") and de.name.lower().endswith(".json") \
                            and len(files) < 300 and is_project_file(Path(de.path)) is not None:
                        files.append({"name": de.name, "path": de.path, "project": True})
                except OSError:
                    continue
        except PermissionError:
            return self._json({"ok": False, "error": "Permesso negato", "path": str(p), "parent": str(p.parent),
                               "shortcuts": self.shortcuts(), "dirs": [], "counts": {}, "mp4s": []})
        self._json({"ok": True, "path": str(p), "parent": str(p.parent) if p.parent != p else "", "kind": kind,
                    "shortcuts": self.shortcuts(), "dirs": dirs[:2000], "counts": quick_counts(p), "mp4s": mp4s,
                    "files": files[:500], "sep": os.sep})

    def api_check_output(self, q) -> None:
        raw = q.get("path", [""])[0].strip()
        if not raw:
            return self._json({"ok": True, "exists": False, "path": ""})
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = self.workdir / p
        exists = p.is_file()
        info = {"ok": True, "path": str(p), "exists": exists, "parent_exists": p.parent.is_dir(),
                "v2_path": str(next_free_variant(p)) if exists else ""}
        if exists:
            info["size_mb"] = human_mb(p.stat().st_size)
            info["url"] = "/api/video?path=" + urllib.parse.quote(str(p))
        self._json(info)

    def api_mp3_duration(self, q) -> None:
        d = q.get("dir", [""])[0]
        files = mv.list_music_files(str(Path(d).expanduser())) if d else []
        out, durs = [], []
        for f in files:
            dur = mv.probe_audio_duration(f)
            durs.append(dur)
            out.append({"name": f.name, "duration": round(dur, 2)})
        total = sum(durs) - mv.MUSIC_CROSSFADE * max(0, len([x for x in durs if x > 0]) - 1) if durs else 0.0
        self._json({"ok": True, "files": out, "total": round(max(0.0, total), 2), "count": len(files),
                    "crossfade": mv.MUSIC_CROSSFADE, "trim_note": "stima prima della rimozione dei silenzi"})

    # ---- media -------------------------------------------------------------------
    def api_faces(self, q) -> None:
        """Quanti visi tocca il cursore "Ammorbidisci visi" nella foto con le regolazioni date (None = rilevatore assente)."""
        assert self.thumbs is not None
        p = Path(q.get("path", [""])[0])
        if not p.is_file() or p.suffix.lower() not in mv.PHOTO_EXTS | mv.RAW_EXTS:
            return self._err("File non trovato", 404)
        geometry = {**(parse_edits(q) or {}), "adj_skin": 0.0, "adj_sharpness": 0.0}
        out, _fc, _fb = mv.apply_photo_edits_and_enhance(self.thumbs.base_image(p, 1600), geometry)
        self._json({"faces": len(mv.find_faces_to_soften(out)) if mv.face_finder().available else None})

    def api_camera(self, q) -> None:
        """Marca/modello della fotocamera (per i manifest creati prima che il campo device esistesse)."""
        p = Path(q.get("path", [""])[0])
        if not p.is_file():
            return self._err("File non trovato", 404)
        ext, dev = p.suffix.lower(), ""
        try:
            if ext in mv.VIDEO_EXTS:
                dev = mv.probe_video_metadata(p).get("device", "") or ""
            elif ext in mv.PHOTO_EXTS or ext in mv.RAW_EXTS:
                dev = mv.extract_photo_metadata(p).get("device", "") or ""
        except Exception:
            dev = ""
        self._json({"device": dev})

    def api_map_preview(self, q) -> None:
        g = lambda k, d="": q.get(k, [d])[0]  # noqa: E731
        data = render_map_preview(map_point(g("fn"), g("fa"), g("fo")), map_point(g("tn"), g("ta"), g("to")),
                                  g("title"), int(float(g("w", "640") or 640)))
        self._send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=300"})

    def api_thumb(self, q) -> None:
        assert self.thumbs is not None
        p = Path(q.get("path", [""])[0])
        if not p.is_file():
            return self._err("File non trovato", 404)
        size = int(float(q.get("size", ["360"])[0]))
        size = max(64, min(2400, size))
        ext = p.suffix.lower()
        if ext in mv.VIDEO_EXTS:
            t = float(q.get("t", ["0.5"])[0] or 0.5)
            rot = int((parse_edits(q) or {}).get("rotate_deg") or 0)
            data = self.thumbs.video(p, size, t, rot if rot in mv.ROTATE_FILTERS else 0)
        elif ext in mv.PHOTO_EXTS or ext in mv.RAW_EXTS:
            data = self.thumbs.photo(p, size, parse_edits(q))
        else:
            return self._err("Formato non supportato", 415)
        self._send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=60"})

    def api_video(self, q) -> None:
        """Streaming video con supporto HTTP Range (206 Partial Content) e download."""
        p = Path(q.get("path", [""])[0])
        if not p.is_file() or p.suffix.lower() not in mv.VIDEO_EXTS:
            return self._err("Video non trovato", 404)
        size = p.stat().st_size
        ctype = mimetypes.guess_type(str(p))[0] or "video/mp4"
        if p.suffix.lower() in (".mov", ".m4v"):
            ctype = "video/mp4"  # i browser riproducono .mov H.264 come mp4
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                elif m.group(2):  # suffisso: ultimi N byte
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if q.get("download", ["0"])[0] == "1":
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(p.name)}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(p, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)


class StudioServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str = "127.0.0.1", port: int = DEFAULT_PORT, workdir: Optional[Path] = None,
                quiet: bool = True, remember: bool = False) -> StudioServer:
    """remember=True: riparte dall'ultima cartella progetti scelta nella web app (se esiste ancora);
    --workdir e' solo la cartella iniziale."""
    wd = Path(workdir).expanduser().resolve() if workdir else mv.default_projects_dir().expanduser()
    if remember:
        last = load_settings().get("workdir")
        if isinstance(last, str) and last and Path(last).is_dir() and not mv.is_inside_code_dir(last, SCRIPT_DIR):
            wd = Path(last).resolve()
    if mv.is_inside_code_dir(wd, SCRIPT_DIR):
        alt = mv.default_projects_dir().expanduser()
        sys.stderr.write(f"[avviso] {wd} e' la cartella del codice: uso la cartella dati {alt}\n")
        wd = alt
    wd.mkdir(parents=True, exist_ok=True)
    wd = wd.resolve()
    handler = type("BoundManifestHandler", (ManifestHandler,), {
        "workdir": wd, "jobs": JobManager(wd), "thumbs": ThumbService(), "python_exe": sys.executable, "quiet": quiet,
        "remember": remember})
    return StudioServer((host, port), handler)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=f"{APP_TITLE} - web app locale")
    ap.add_argument("--host", default="127.0.0.1", help="indirizzo di ascolto (0.0.0.0 per la rete locale)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--workdir", default=None, help="cartella iniziale dei progetti .json (default: <cartella dati>/progetti, "
                    "cioe' ~/MontaggioVacanze-dati/progetti o $MONTAGGIO_DATA_DIR/progetti); nella web app si puo' cambiare "
                    "e viene ricordata. Non puo' essere la cartella del codice")
    ap.add_argument("--migra-progetti", nargs="?", const=str(SCRIPT_DIR), default=None, metavar="DA",
                    help="sposta i progetti .json (e i video prodotti accanto) dalla cartella DA (default: la cartella del "
                    "codice) alla cartella progetti, poi esce")
    ap.add_argument("--no-remember", action="store_true", help="non ricordare la cartella progetti scelta nella web app")
    ap.add_argument("--no-browser", action="store_true", help="non aprire il browser")
    ap.add_argument("--verbose", action="store_true", help="log delle richieste HTTP")
    args = ap.parse_args(argv)
    if args.migra_progetti:
        dst = Path(args.workdir).expanduser() if args.workdir else None
        if dst is None:
            last = load_settings().get("workdir")
            dst = Path(last) if isinstance(last, str) and last and not mv.is_inside_code_dir(last, SCRIPT_DIR) \
                else mv.default_projects_dir()
        if mv.is_inside_code_dir(dst, SCRIPT_DIR):
            print("La cartella di destinazione e' dentro la cartella del codice: usa --workdir", file=sys.stderr)
            return 2
        res = mv.migrate_projects(Path(args.migra_progetti), dst)
        print(f"Progetti spostati in {res['dst']}: {len(res['moved'])}")
        for n in res["moved"]:
            print("  🗂", n)
        for n in res["outputs"]:
            print("  🎬", n)
        for e in res["errors"]:
            print("  ⚠", e)
        return 1 if res["errors"] else 0
    srv = make_server(args.host, args.port, Path(args.workdir) if args.workdir else None, quiet=not args.verbose,
                      remember=not args.no_remember)
    host_show = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{host_show}:{srv.server_address[1]}/"
    print(f"{APP_TITLE} {mv.APP_VERSION}")
    print(f"  cartella progetti: {srv.RequestHandlerClass.workdir}")  # type: ignore[attr-defined]
    legacy = mv.find_projects(SCRIPT_DIR)
    if legacy:
        print(f"  ⚠ {len(legacy)} progetti ancora nella cartella del codice: spostali con --migra-progetti "
              "o dal pulsante nella finestra 'Scegli il progetto'")
    print(f"  apri: {url}   (Ctrl+C per uscire)", flush=True)
    if not args.no_browser and is_desktop_session():
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nArresto...")
    finally:
        jobs = srv.RequestHandlerClass.jobs  # type: ignore[attr-defined]
        if jobs is not None:
            jobs.cancel()
        srv.server_close()
    return 0


# =============================================================================
#  Frontend (HTML/CSS/JS dark mode in un unico file)
# =============================================================================
INDEX_HTML = r"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Manifest Studio</title>
<style>
:root{--bg:#121318;--panel:#1b1d24;--panel2:#23262f;--line:#2f333e;--text:#e7e8ec;--mute:#9a9fad;--acc:#4f8cff;--ok:#2fae61;--bad:#d64545;--warn:#e0a526;--r:10px}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif}
button,input,select{font:inherit;color:inherit}
button{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:6px 11px;cursor:pointer;white-space:nowrap}
button:hover{border-color:#4a5060;background:#2a2e38}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
button.ok{background:var(--ok);border-color:var(--ok);color:#fff}
button.bad{background:var(--bad);border-color:var(--bad);color:#fff}
button:disabled{opacity:.45;cursor:default}
input[type=text],input[type=number],input[type=datetime-local],select{background:#14161c;border:1px solid var(--line);border-radius:7px;padding:6px 8px;min-width:0}
input[type=number]{width:74px}
header{position:sticky;top:0;z-index:20;background:#16181ecc;backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:10px 16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
header h1{font-size:16px;margin:0 10px 0 0;white-space:nowrap}
header .sp{flex:1}
header .render{display:inline-flex;gap:8px;align-items:center}
main{padding:14px 16px 160px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:12px 14px;margin-bottom:12px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0}
.row label.l{width:118px;color:var(--mute)}
.row .grow{flex:1;min-width:220px}
.badge{display:inline-block;padding:2px 8px;border-radius:20px;font-size:12px;border:1px solid var(--line);background:var(--panel2)}
.badge.ok{background:#173d27;border-color:#2b7a4b;color:#9ff0bf}
.badge.warn{background:#463812;border-color:#8c6d1d;color:#ffd77a}
.mute{color:var(--mute)}
.filters{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.filters button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.filters .cnt{opacity:.75;margin-left:4px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px;margin-top:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);overflow:hidden;display:flex;flex-direction:column}
.card .bar{display:flex;align-items:center;justify-content:space-between;padding:6px 8px;font-weight:700;font-size:12.5px;letter-spacing:.3px}
.card .bar.in{background:#1e6e3e;color:#eafff1}
.card .bar.out{background:#8e2525;color:#ffecec}
.card .bar.flt{background:#5b3f0f;color:#ffe7b8}
.card .note .flt{color:#ffcf7a}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chips button{padding:4px 9px;font-size:12.5px}
.chips button.off{background:#4a1d1d;border-color:#8e2525;color:#ffb3b3;text-decoration:line-through}
.chips button.out{opacity:.4}
.chips .cnt{opacity:.7;margin-left:4px;font-size:11.5px}
#m-filter h3{font-size:13.5px;margin:14px 0 6px;color:#dfe3ec}
#m-filter .frow{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:4px}
#btn-filter.on{background:#5b3f0f;border-color:#b07a1c;color:#ffe7b8}
.card .bar button{padding:3px 8px;font-size:12px;background:#00000030;border-color:#ffffff40;color:#fff}
.card .th{position:relative;aspect-ratio:16/10;background:#0c0d10;cursor:zoom-in;overflow:hidden}
.card .th img{width:100%;height:100%;object-fit:contain;display:block}
.card.excl .th img{filter:grayscale(1) brightness(.45)}
.card .tags{position:absolute;left:6px;top:6px;display:flex;gap:4px;flex-wrap:wrap}
.card .tags span{background:#000a;border-radius:6px;padding:1px 6px;font-size:12px}
.card .body{padding:8px;display:flex;flex-direction:column;gap:6px}
.card .name{font-size:12px;color:var(--mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .loc{width:100%}
.card .meta{display:flex;gap:6px;align-items:center;font-size:12px;color:var(--mute)}
.card .meta input{width:62px;padding:3px 6px}
.card .note{font-size:12px;color:#c7cad3;min-height:16px}
.card .note.forced{color:#9ff0bf}
.mapth{width:100%;height:100%;display:flex;align-items:center;justify-content:center;flex-direction:column;background:radial-gradient(circle at 50% 40%,#22436a,#0f1b2b);color:#fff;font-weight:600;gap:6px;text-align:center;padding:10px}
header .render{margin-left:auto}
#proj[inert]{opacity:.55}
#jobpanel{position:fixed;left:0;right:0;bottom:0;z-index:30;background:#16181ef2;border-top:1px solid var(--line);padding:10px 16px;display:none}
#jobpanel .pbar{height:10px;background:#0c0d10;border-radius:6px;overflow:hidden;flex:1;min-width:160px}
#jobpanel .pbar div{height:100%;width:0;background:linear-gradient(90deg,#3b7cff,#41c48a);transition:width .3s}
#joblog{display:none;max-height:200px;overflow:auto;background:#0b0c0f;border:1px solid var(--line);border-radius:8px;padding:8px;font:12px/1.35 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;margin-top:8px}
#player{display:none;margin-top:8px}
#dl{color:#cfe0ff;text-decoration:none}
#player video{max-width:min(860px,100%);max-height:52vh;border-radius:8px;background:#000}
.modal{position:fixed;inset:0;background:#000b;z-index:50;display:none;align-items:center;justify-content:center;padding:16px}
.modal.show{display:flex}
.modal .box{background:var(--panel);border:1px solid var(--line);border-radius:14px;max-width:760px;width:100%;max-height:92vh;overflow:auto;padding:16px 18px}
.modal h2{margin:0 0 10px;font-size:17px}
.modal .acts{display:flex;justify-content:flex-end;gap:8px;margin-top:14px;flex-wrap:wrap}
.chk{display:inline-flex;gap:6px;align-items:center;margin-right:14px;white-space:nowrap}
.blist{border:1px solid var(--line);border-radius:8px;max-height:300px;overflow:auto;margin-top:8px}
.blist div{padding:6px 10px;border-bottom:1px solid #262a33;cursor:pointer}
.blist div:hover{background:#262a33}
.shortcuts{display:flex;gap:6px;flex-wrap:wrap}
.shortcuts button{font-size:12.5px;padding:4px 9px}
#lightbox .box{max-width:1280px;display:flex;gap:14px;flex-wrap:wrap}
#lb-view{flex:1 1 640px;min-width:300px;display:flex;align-items:center;justify-content:center;background:#0b0c0f;border-radius:10px;min-height:50vh;position:relative}
#lb-view img,#lb-view video{max-width:100%;max-height:78vh;display:block}
.vrot{position:relative;overflow:hidden}
#lb-view .vrot video{position:absolute;left:50%;top:50%;max-width:none;max-height:none}
#lb-side{flex:0 0 300px;display:flex;flex-direction:column;gap:8px}
.sl{display:flex;flex-direction:column;gap:2px}
.sl .h{display:flex;justify-content:space-between;font-size:13px}
.sl input[type=range]{width:100%}
.lb-nav{position:absolute;top:50%;transform:translateY(-50%);background:#0008;border:none;font-size:22px;padding:10px 12px}
#lb-prev{left:6px}#lb-next{right:6px}
#lb-inc{position:absolute;left:8px;top:8px;z-index:3;font-size:15px;font-weight:600;padding:9px 14px;border-radius:22px;box-shadow:0 2px 8px #0008;touch-action:manipulation}
#lb-inc.on{background:var(--ok);border-color:var(--ok);color:#fff}
#lb-inc.off{background:var(--bad);border-color:var(--bad);color:#fff}
#lb-inc.flt{background:#8c6d1d;border-color:#c79a2a;color:#fff}
#lb-incside{font-weight:600;padding:9px 12px}
#lb-incside.on{border-color:var(--ok)}#lb-incside.off{border-color:var(--bad)}
#crop-layer{position:absolute;z-index:4;touch-action:none}
#crop-shade{position:absolute;inset:0;overflow:hidden;pointer-events:none}
#crop-frame{position:absolute;cursor:move;touch-action:none}
#crop-box{position:absolute;box-shadow:0 0 0 9999px #000a;outline:2px solid #fff;pointer-events:none;
  background-image:linear-gradient(#fff6,#fff6),linear-gradient(#fff6,#fff6),linear-gradient(#fff6,#fff6),linear-gradient(#fff6,#fff6);
  background-size:1px 100%,1px 100%,100% 1px,100% 1px;background-position:33.33% 0,66.66% 0,0 33.33%,0 66.66%;background-repeat:no-repeat}
#crop-frame .h{position:absolute;width:26px;height:26px;margin:-13px 0 0 -13px;background:#fff;border:2px solid var(--acc);border-radius:50%;touch-action:none}
#crop-bar{display:none;flex-direction:column;gap:8px}
#crop-bar .ar button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.spin{position:absolute;right:10px;top:10px;font-size:12px;background:#000a;padding:2px 8px;border-radius:6px;display:none}
#lb-map{border-top:1px solid var(--line);padding-top:8px;flex-direction:column;gap:6px}
#lb-map select,#lb-map input[type=text]{width:100%}
.mapth img.mapimg{width:100%;height:100%;object-fit:cover;position:absolute;inset:0}
.card .addmap{padding:2px 6px;font-size:12px}
#lb-view img.mapimg{max-width:100%;max-height:100%;object-fit:contain}
#lb-time{border-top:1px solid var(--line);padding-top:8px;display:flex;flex-direction:column;gap:6px}
#lb-time .row{margin:0;flex-wrap:wrap;gap:6px}
#t-dt{color:inherit;color-scheme:dark}
#m-time .box{max-width:940px}
#m-time h3{font-size:13.5px;margin:14px 0 6px;color:#dfe3ec}
#m-time input[type=datetime-local]{color:inherit;color-scheme:dark}
.tr{display:grid;grid-template-columns:minmax(0,1fr) auto 70px 92px;gap:8px;align-items:center;padding:6px 4px;border-bottom:1px solid #262a33;font-size:13px}
.tr.per{padding-left:22px}
.tr>button{justify-self:end}
.tr .p,.tr .c{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.tr .c input{width:92px}
.tr input.err{border-color:var(--bad)}
.tr .n{text-align:right;color:var(--mute)}
#t-pick{margin-top:10px;padding:10px;border:1px solid var(--acc);border-radius:10px;background:var(--panel2)}
#t-strip{display:flex;gap:6px;overflow-x:auto;padding:6px 0}
#t-strip button{flex:0 0 auto;padding:3px;font-size:11.5px;text-align:center}
#t-strip button.on{border-color:var(--acc);background:#24324a}
#t-strip img{display:block;width:104px;height:70px;object-fit:cover;border-radius:5px;margin-bottom:2px;background:#0c0d10}
#t-big{max-width:min(340px,100%);max-height:220px;border-radius:8px}
#t-prevw{max-height:300px;overflow:auto}
.tp{display:grid;grid-template-columns:54px minmax(0,1.1fr) minmax(0,1fr);gap:10px;align-items:center;padding:3px 6px;font-size:12.5px;border-left:3px solid transparent;color:var(--mute)}
.tp.ch{border-left-color:var(--acc);background:#1f2736;color:var(--text)}
.tp img{width:54px;height:36px;object-fit:cover;border-radius:4px;background:#0c0d10;display:block}
.tp div{overflow:hidden;text-overflow:ellipsis}
.tp.gap{display:block;text-align:center;padding:0}
.twarn{color:#ffd77a;font-size:13px;margin:4px 0}
@media (max-width:700px){.tr{grid-template-columns:1fr auto auto}.tr .p{grid-column:1/-1}}
#m-proj .box{max-width:860px}
.plist{display:flex;flex-direction:column;gap:6px;max-height:46vh;overflow:auto;margin-top:8px}
.pitem{display:flex;gap:12px;align-items:center;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:9px 12px;cursor:pointer}
.pitem:hover{border-color:var(--acc)}
.pitem.cur{border-color:var(--ok)}
.pitem .t{font-weight:600}
.pitem .m{font-size:12px;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pitem .g{flex:1;min-width:0}
#wdbar code{background:#0b0c0f;padding:3px 7px;border-radius:6px;word-break:break-all}
.toast{position:fixed;right:16px;top:64px;z-index:99999;background:#24324a;border:1px solid #3a5a8c;padding:8px 14px;border-radius:9px;display:none;max-width:420px}
@media (max-width:700px){.row label.l{width:100%}#lb-side{flex:1 1 100%}}
</style>
</head>
<body>
<header>
  <h1>🎬 Manifest Studio <span class="mute" style="font-weight:400">v__APP_VERSION__</span></h1>
  <button id="btn-projects" title="Scegli il progetto e la cartella dei progetti">📂 Progetti</button>
  <select id="projsel" title="Progetti .json nella cartella di lavoro"></select>
  <button id="btn-new" class="pri">＋ Nuovo Progetto</button>
  <button id="btn-reanalyze" title="Rilegge foto e video e aggiorna i nomi dei luoghi senza toccare il tuo lavoro: selezione, durate, ordine, mappe e correzioni restano">🔄 Ri-analizza</button>
  <button id="btn-newtl" title="Propone da capo selezione, durate, ordine e mappe in un nuovo progetto (_V2, _V3…). Questo progetto resta com'è">✨ Nuova timeline</button>
  <button id="btn-save">💾 Salva</button>
  <span id="savestate" class="mute"></span>
  <span class="sp"></span>
  <span class="render"><select id="f-format"><option value="360p">360p (anteprima rapida)</option><option value="720p">720p (anteprima)</option><option value="1080p">1080p (Full HD)</option><option value="2k">2K (2560×1440)</option><option value="4k">4K (3840×2160)</option><option value="youtube">YouTube (4K, qualità massima)</option></select>
  <button id="btn-render" class="ok">🎬 RENDER</button></span>
</header>
<main>
  <div id="empty" class="panel" style="display:none">
    <h2 style="margin-top:0">Benvenuto 👋</h2>
    <p>Cartella dei progetti: <code id="wd"></code>. Scegli un progetto esistente, cambia cartella oppure crea un nuovo progetto scegliendo la cartella con foto e video: l'analisi AI preparerà la selezione, che potrai rifinire qui.</p>
    <button onclick="openProjects()">📂 Scegli progetto…</button> <button class="pri" onclick="openNew()">＋ Nuovo Progetto</button>
  </div>
  <div id="proj" style="display:none">
    <div class="panel">
      <div class="row"><label class="l">📁 Media</label><input type="text" id="f-media" class="grow" readonly><span id="f-mwarn" class="badge warn" style="display:none" title="Scegli con Sfoglia… dove si trova questa cartella su questo PC, oppure configura le Radici media"></span><button onclick="browse('media','f-media')">Sfoglia…</button><button id="btn-refresh" title="Dopo aver rinominato, ruotato, aggiunto o tolto file: aggiorna l'elenco in pochi secondi, senza rianalizzare tutto e senza toccare le tue scelte">📋 Aggiorna lista</button>
        <label class="chk" title="Legge foto e video anche dentro le sottocartelle"><input type="checkbox" id="f-rec" checked>Includi sottocartelle</label>
        <label class="chk" title="Non caricare le foto RAW (CR2, NEF, ARW, DNG…): di solito c'è già il JPEG"><input type="checkbox" id="f-noraw" checked>Escludi RAW</label></div>
      <div class="row"><label class="l">🎵 MP3</label><input type="text" id="f-music" class="grow"><button onclick="browse('mp3','f-music')">Sfoglia…</button>
        <span id="mp3info" class="badge">–</span><button id="btn-fit">⏱ Adatta foto MP3 (3-5s)</button></div>
      <div class="row"><label class="l">🎬 Output</label><input type="text" id="f-output" class="grow"><button onclick="browse('output','f-output')">Sfoglia…</button>
        <span id="outbadge" class="badge">–</span><button id="btn-openmp4" style="display:none">▶ Apri MP4</button></div>
      <div class="row"><label class="l">Titolo</label><input type="text" id="f-title" class="grow"><label class="mute">Sottotitolo</label><input type="text" id="f-subtitle" class="grow"></div>
      <div class="row"><label class="l">📍 Luoghi</label><select id="f-place" title="Dettaglio del luogo mostrato nel video (vale per anteprime e render)"><option value="localita">località: luogo • quartiere, città, paese</option><option value="quartiere">quartiere, città, paese</option><option value="citta">città, paese</option><option value="paese">solo paese</option></select><span id="place-ex" class="mute"></span></div>
      <div class="row"><label class="l">🎞 Nitidezza video</label><select id="f-vsharp" title="Nitidezza aggiunta ai video nelle anteprime e nel render, più forte quando vengono ingranditi (le foto non cambiano)"><option value="no">nessuna</option><option value="leggera">leggera</option><option value="normale">normale</option><option value="forte">forte</option></select></div>
      <div class="row"><label class="l">Stima</label><span id="estimate" class="mute"></span></div>
    </div>
    <div class="panel">
      <div class="filters" id="filters"></div>
      <div class="row" style="margin-top:8px">
        <input type="text" id="search" placeholder="🔍 Cerca per nome, luogo, nota…" class="grow">
        <button id="bulk-in" title="Mette nel video tutte le schede mostrate qui sotto, con la vista e la ricerca attuali">✓ Includi mostrati</button><button id="bulk-out" title="Toglie dal video tutte le schede mostrate qui sotto, con la vista e la ricerca attuali">✕ Escludi mostrati</button>
        <label class="mute">Durata dei mostrati</label><input type="number" id="bulk-dur" step="0.5" min="1" max="30" value="4"><button id="bulk-dur-btn">Applica</button>
        <button id="btn-times" title="Correggi data/ora di una fotocamera con l'orologio sbagliato e riordina la timeline">🕒 Orari fotocamere</button>
        <button id="btn-filter" title="Scegli quali media entrano nel video: periodo, giorni, fasce orarie, fotocamere, tipo, cartelle">⛔ Filtro media</button>
      </div>
    </div>
    <div class="grid" id="grid"></div>
  </div>
</main>

<div id="jobpanel">
  <div class="row" style="margin:0">
    <b id="jobtitle">Elaborazione</b><span id="jobstage" class="mute"></span>
    <div class="pbar"><div id="jobbar"></div></div><span id="jobpct">0%</span><span id="jobeta" class="mute"></span>
    <button id="btn-log">📜 Log</button><button id="btn-cancel" class="bad">Annulla</button><button id="btn-closejob">✕</button>
  </div>
  <div id="joblog"></div>
  <div id="player"><video id="video" controls preload="metadata"></video>
    <div class="row"><a id="dl" class="badge" href="#" download>⬇ Scarica MP4</a><span id="vidpath" class="mute"></span></div></div>
</div>

<div class="modal" id="m-new"><div class="box">
  <h2>＋ Nuovo Progetto</h2>
  <div class="row"><label class="l">Cartella progetto</label><input type="text" id="n-wd" class="grow" title="Dove salvare il file .json del progetto"><button onclick="browse('workdir','n-wd')">📁</button></div>
  <div class="row"><label class="l">Nome file</label><input type="text" id="n-name" class="grow" placeholder="estate_2026.json"></div>
  <div class="row"><label class="l">Cartella media</label><input type="text" id="n-media" class="grow"><button onclick="browse('media','n-media')">📁</button></div>
  <div class="row"><label class="l"></label>
    <label class="chk" title="Legge foto e video anche dentro le sottocartelle"><input type="checkbox" id="n-rec" checked>Includi sottocartelle</label>
    <label class="chk" title="Non caricare le foto RAW (CR2, NEF, ARW, DNG…): di solito c'è già il JPEG"><input type="checkbox" id="n-noraw" checked>Escludi RAW</label>
    <span class="mute" id="n-mcount"></span></div>
  <div class="row"><label class="l">Cartella MP3</label><input type="text" id="n-music" class="grow"><button onclick="browse('mp3','n-music')">📁</button></div>
  <div class="row"><label class="l">File output .mp4</label><input type="text" id="n-output" class="grow"><button onclick="browse('output','n-output')">📁</button><span id="n-outbadge" class="badge">–</span></div>
  <div class="row"><label class="l">Titolo</label><input type="text" id="n-title" class="grow" placeholder="Estate 2026"></div>
  <div class="row"><label class="l">Sottotitolo</label><input type="text" id="n-subtitle" class="grow" placeholder="(automatico dal periodo)"></div>
  <div class="row"><label class="l">Foto (s)</label>min <input type="number" id="n-min" value="3" step="0.5" min="1"> max <input type="number" id="n-max" value="5" step="0.5" min="1">
    <label class="mute" style="margin-left:12px">Max video (s)</label><input type="number" id="n-maxv" value="10" step="1" min="0"></div>
  <div class="row" id="n-opts">
    <label class="chk"><input type="checkbox" data-o="highlights" checked>Highlights video</label>
    <label class="chk"><input type="checkbox" data-o="straighten" checked>Raddrizza orizzonte</label>
    <label class="chk"><input type="checkbox" data-o="fix_anomalies" checked>Correggi teletrasporti</label>
    <label class="chk"><input type="checkbox" data-o="keep_duplicates">Tieni duplicati</label>
    <label class="chk"><input type="checkbox" data-o="map" checked>Mappe animate</label>
    <label class="chk"><input type="checkbox" data-o="trim_silence" checked>Taglia silenzi MP3</label>
    <label class="chk"><input type="checkbox" data-o="beat_sync" checked>Beat-sync</label>
    <label class="chk"><input type="checkbox" data-o="chapters" checked>Capitoli MP4</label>
    <label class="chk"><input type="checkbox" data-o="video_audio" checked>Audio dei video</label>
    <label class="chk"><input type="checkbox" data-o="offline">Offline</label>
    <label class="chk"><input type="checkbox" data-o="cpu">Solo CPU</label>
    <label class="chk" title="Quando due file hanno lo stesso nome (es. IMG_1234), abbinali come stesso scatto solo se vengono dalla stessa cartella e dallo stesso dispositivo">Abbina per nome <select data-o="name_match"><option value="strict">prudente</option><option value="loose">sempre</option><option value="off">mai</option></select></label>
    <label class="chk">Sfondo verticali <select data-o="vertical_bg"><option>blur</option><option>dark</option><option>black</option></select></label>
    <label class="chk" title="Quanto dettaglio mostrare nella fascia del luogo durante il video">Dettaglio luoghi <select data-o="place_detail"><option value="localita">località (luogo, quartiere, città, paese)</option><option value="quartiere">quartiere, città, paese</option><option value="citta">città, paese</option><option value="paese">solo paese</option></select></label>
  </div>
  <div class="acts"><button onclick="closeModal('m-new')">Annulla</button><button class="pri" onclick="createProject()">Crea e analizza</button></div>
</div></div>

<div class="modal" id="m-browse"><div class="box">
  <h2 id="b-title">Scegli cartella</h2>
  <div class="shortcuts" id="b-short"></div>
  <div class="row"><button id="b-up">⬆ Su</button><input type="text" id="b-path" class="grow"><button id="b-go">Vai</button><button id="b-mkbtn" title="Crea una nuova cartella qui dentro">📁＋ Nuova cartella</button></div>
  <div class="row" id="b-mkrow" style="display:none"><label class="l">Nuova cartella</label><input type="text" id="b-mkname" class="grow" placeholder="nome della cartella"><button class="pri" id="b-mkok">Crea</button><button id="b-mkno">Annulla</button></div>
  <div class="row mute" id="b-counts"></div>
  <div class="row" id="b-mediaopts" style="display:none">
    <label class="chk" title="Legge foto e video anche dentro le sottocartelle"><input type="checkbox" id="b-rec" checked>Includi sottocartelle</label>
    <label class="chk" title="Non caricare le foto RAW (CR2, NEF, ARW, DNG…): se accanto c'è il JPEG dello stesso scatto il RAW viene comunque saltato"><input type="checkbox" id="b-noraw" checked>Escludi RAW</label>
    <b id="b-will"></b></div>
  <div class="blist" id="b-list"></div>
  <div id="b-jsonwrap" style="display:none"><div class="row"><b>Progetti .json in questa cartella</b> <span class="mute">(clic per aprire)</span></div><div class="blist" id="b-json"></div></div>
  <div id="b-mp4wrap" style="display:none"><div class="row"><b>MP4 già presenti</b></div><div class="blist" id="b-mp4"></div>
    <div class="row"><label class="l">Nome file</label><input type="text" id="b-fname" class="grow" value="vacanze.mp4"></div></div>
  <div class="acts"><button onclick="closeModal('m-browse')">Annulla</button><button class="pri" id="b-choose">Scegli questa cartella</button></div>
</div></div>

<div class="modal" id="m-proj"><div class="box">
  <h2>📂 Scegli il progetto</h2>
  <div class="row" id="wdbar"><label class="l">Cartella progetti</label><code id="p-wd" class="grow"></code><button id="p-chwd">📁 Cambia cartella…</button></div>
  <div class="row" id="p-recent"></div>
  <div class="row" id="p-legacy" style="background:#463812;border:1px solid #8c6d1d;border-radius:8px;padding:6px 10px;display:none"></div>
  <div class="plist" id="p-list"></div>
  <div class="acts"><button id="p-openfile">📄 Apri un file .json…</button><button id="p-roots" title="Dove si trovano foto, musica e video su questo PC">🗂 Radici media…</button><span class="sp" style="flex:1"></span><button onclick="closeModal('m-proj')">Chiudi</button><button class="pri" id="p-new">＋ Nuovo Progetto</button></div>
</div></div>

<div class="modal" id="m-roots"><div class="box" style="max-width:760px">
  <h2>🗂 Radici media di questo PC</h2>
  <p class="mute">Se usi l'app su più PC e foto, musica o video stanno in percorsi diversi, dai lo stesso <b>nome</b> alla stessa
  cartella su ogni PC (es. <code>FOTO</code> = <code>/media/walter/HD/Foto</code> qui, <code>/mnt/nas/Foto</code> sull'altro).
  I progetti salvano i percorsi rispetto a queste radici e si aprono su entrambi i PC senza modifiche.
  Le foto e i video si ritrovano comunque dentro la cartella media del progetto: basta che la cartella media sia giusta.</p>
  <div id="r-list"></div>
  <div class="row"><button id="r-add">＋ Aggiungi radice</button></div>
  <h2>🎬 Cartella dei video finali</h2>
  <p class="mute">I nuovi progetti salvano qui il video. Vale solo per questo PC; se è vuota, il video va accanto al progetto.</p>
  <div class="row"><input type="text" id="r-output" class="grow"><button onclick="browse('workdir','r-output')">📁</button><span id="r-outwarn" class="badge warn" style="display:none">⚠ non trovata su questo PC</span></div>
  <p class="mute" id="r-info"></p>
  <div class="acts"><button onclick="closeModal('m-roots')">Annulla</button><button class="pri" id="r-save">Salva</button></div>
</div></div>

<div class="modal" id="m-over"><div class="box" style="max-width:520px">
  <h2>⚠ Il file di output esiste già</h2>
  <p id="o-text"></p>
  <div class="acts"><button onclick="closeModal('m-over')">Annulla</button><button id="o-v2">Usa _v2.mp4</button><button class="bad" id="o-over">Sovrascrivi</button></div>
</div></div>

<div class="modal" id="m-time"><div class="box">
  <h2>🕒 Correggi l'orologio delle fotocamere</h2>
  <p class="mute" style="margin-top:0">Scrivi di quanto spostare gli orari, ad esempio <code>+1h</code>, <code>-2h30m</code>, <code>+0:42</code> o <code>+1d</code>, per tutto il viaggio oppure solo per un periodo. Il periodo si riferisce all'orario originale della fotocamera e, dove c'è, vale al posto della correzione di tutto il viaggio. I file originali non vengono toccati.</p>
  <div id="t-rows"></div>
  <div id="t-pick" style="display:none"></div>
  <h3>👁 Anteprima</h3>
  <div id="t-sum"></div>
  <div id="t-prevw"></div>
  <div class="acts"><button onclick="closeModal('m-time')">Annulla</button><button class="pri" id="t-devs-apply">Applica e riordina</button></div>
</div></div>

<div class="modal" id="m-filter"><div class="box" style="max-width:760px">
  <h2>⛔ Filtro media: scegli cosa entra nel video</h2>
  <p class="mute" style="margin-top:0">I media fuori filtro <b>non entrano nel video</b> e non compaiono nella griglia, ma restano nel progetto (vista «Fuori filtro»): puoi cambiare o togliere il filtro quando vuoi. Le date usano l'orario corretto (🕒). Un singolo file resta sempre forzabile nel video dalla sua scheda.</p>
  <label><input type="checkbox" id="fl-on" checked> Filtro attivo</label>
  <h3>📅 Periodo da includere</h3>
  <div class="frow">Dal <input type="date" id="fl-from-d"><input type="time" id="fl-from-t" title="ora (facoltativa)"> al <input type="date" id="fl-to-d"><input type="time" id="fl-to-t" title="ora (facoltativa, inclusa)"><button id="fl-per-clear" title="Nessun limite di periodo">✕ tutto il periodo</button></div>
  <h3>🗓 Giorni <span class="mute" style="font-weight:400">— clic per escludere / rimettere un giorno</span></h3>
  <div class="chips" id="fl-days"></div>
  <h3>⏰ Fasce orarie da escludere</h3>
  <div id="fl-ranges"></div><button id="fl-addrange">＋ Aggiungi fascia</button>
  <h3>📷 Fotocamere / telefoni</h3><div class="chips" id="fl-devs"></div>
  <h3>🎞 Tipo</h3><div class="chips" id="fl-kinds"></div>
  <div id="fl-folders-box"><h3>📁 Cartelle</h3><div class="chips" id="fl-folders"></div></div>
  <div style="margin-top:12px"><label><input type="checkbox" id="fl-undated"> Escludi i media senza data</label></div>
  <div style="margin-top:12px"><span class="badge" id="fl-sum"></span></div>
  <div class="acts"><button onclick="closeModal('m-filter')">Annulla</button><button id="fl-clear">Rimuovi filtro</button><button class="pri" id="fl-apply">Applica</button></div>
</div></div>

<div class="modal" id="lightbox"><div class="box">
  <div id="lb-view"><button id="lb-inc" title="Includi/escludi dal video (Spazio)"></button><button class="lb-nav" id="lb-prev">‹</button><button class="lb-nav" id="lb-next">›</button><span class="spin" id="lb-spin">⏳</span></div>
  <div id="lb-side">
    <div class="row" style="justify-content:space-between;margin:0"><b id="lb-name"></b><button onclick="closeLB()">✕</button></div>
    <div class="row" style="margin:0;gap:8px;align-items:center"><div id="lb-status"></div><button id="lb-incside" class="grow" title="Includi/escludi dal video (Spazio)"></button></div>
    <div class="mute" id="lb-info" style="font-size:12px"></div>
    <div id="lb-time">
      <div class="row"><b>🕒 Data e ora</b><span class="mute" id="t-pos" style="font-size:12px"></span></div>
      <div class="row"><input type="datetime-local" step="1" id="t-dt" class="grow"></div>
      <div class="row"><button id="t-one" title="Imposta questo orario solo per questo file">Solo questo file</button><button id="t-dev" class="pri" title="Sposta di quanto serve TUTTI i file della stessa fotocamera (orologio della fotocamera sbagliato)">Tutta la fotocamera</button><button id="t-per" title="Sposta solo i file che questa fotocamera ha scattato in un giorno o in un intervallo di tempo">Questa fotocamera, in un periodo…</button></div>
      <div class="row"><button id="t-prev" title="Sposta questo file prima del precedente nella timeline">⇠ Sposta prima</button><button id="t-next" title="Sposta questo file dopo il successivo nella timeline">Sposta dopo ⇢</button></div>
      <div class="row"><button id="t-reset" style="display:none">↩ Annulla orario di questo file</button><button id="t-devreset" style="display:none"></button></div>
      <div class="mute" id="t-note" style="font-size:12px"></div>
    </div>
    <div id="lb-map" style="display:none">
      <div class="row"><b>🗺 Mappa</b><span class="mute" id="mp-kind" style="font-size:12px"></span></div>
      <label class="mute" style="font-size:12px">Partenza</label><select id="mp-from" class="grow"></select>
      <label class="mute" style="font-size:12px">Arrivo</label><select id="mp-to" class="grow"></select>
      <div class="mute" style="font-size:12px">Stesso luogo in partenza e arrivo = mappa “siamo qui” senza percorso.</div>
      <details id="mp-other"><summary class="mute" style="font-size:12px;cursor:pointer">➕ Un luogo che non è nelle foto</summary>
        <div class="row"><input type="text" id="mp-oname" placeholder="Nome (es. Passo dello Stelvio)" class="grow"></div>
        <div class="row"><input type="text" id="mp-ocoord" placeholder="Coordinate, es. 46.5286, 10.4533" class="grow"></div>
        <div class="row"><button id="mp-oadd">Aggiungi ai luoghi</button></div>
        <div class="mute" style="font-size:12px">Le coordinate si copiano da Google Maps (clic destro sul punto).</div>
      </details>
      <div class="row"><input type="text" id="mp-title" placeholder="Didascalia (vuoto = automatica)" class="grow"></div>
      <div class="row"><button id="mp-del">🗑 Elimina questa mappa</button></div>
    </div>
    <div id="lb-vedit" style="display:none">
      <div class="row"><button id="v-rl">↺ Ruota -90°</button><button id="v-rr">↻ Ruota +90°</button></div>
      <div class="row" id="v-bar"><button id="v-play" title="Riproduci / pausa">⏯</button><input type="range" id="v-seek" class="grow" min="0" max="1" step="0.001" value="0"></div>
      <div class="mute" style="font-size:12px">La rotazione vale per anteprime e video finale; il file originale non viene toccato.</div>
    </div>
    <div id="lb-edit">
     <div id="crop-bar">
      <b>✂ Ritaglia</b>
      <div class="row ar" id="crop-ar"><button data-ar="0" class="on">Libero</button><button data-ar="1.7778">16:9</button><button data-ar="1.3333">4:3</button><button data-ar="1.5">3:2</button><button data-ar="1">1:1</button><button data-ar="0.5625">9:16</button></div>
      <div class="mute" style="font-size:12px">Trascina il riquadro per spostarlo, i pallini per ridimensionarlo. 16:9 riempie lo schermo del video senza altri tagli.</div>
      <div class="row"><button class="pri" id="crop-ok">✓ Applica ritaglio</button><button id="crop-cancel">Annulla</button></div>
      <div class="row"><button id="crop-clear">🗑 Rimuovi ritaglio</button></div>
     </div>
     <div id="e-tools">
      <div class="row"><button id="e-rl">↺ Ruota -90°</button><button id="e-rr">↻ Ruota +90°</button></div>
      <div class="row"><button id="e-crop">✂ Ritaglia…</button><span class="mute" id="e-cropinfo" style="font-size:12px"></span></div>
      <div class="row"><button id="e-auto">✨ Migliora (Auto)</button><button id="e-orig" title="Tieni premuto per confrontare">👁 Originale</button></div>
      <label class="chk mute"><input type="checkbox" id="e-noauto"> Nessun ritocco automatico</label>
      <div id="sliders"></div>
      <div class="mute" id="e-faces" style="font-size:12px"></div>
      <div class="row"><button id="e-reset">🔄 Ripristina foto originale</button></div>
      <div class="mute" style="font-size:12px">Doppio clic su un cursore per azzerarlo. Tastiera: ← → naviga, Spazio includi/escludi, Esc chiudi. Su tablet: scorri col dito sulla foto per passare alla successiva.</div>
     </div>
    </div>
  </div>
</div></div>
<div class="toast" id="toast"></div>

<script>
"use strict";
const $=s=>document.querySelector(s);
// ---------- lingua dell'interfaccia ----------
// I testi nel codice sono in italiano e fanno da chiave nel catalogo lingue/<codice>.json (se manca, resta l'italiano).
// T("testo") o T`testo con ${valori}` (chiave "testo con {0}") per i testi dell'interfaccia;
// TD(testo) per testi italiani gia' composti: note e motivi salvati nel progetto, errori e fasi inviati dal server.
const I18N=__I18N__;
const LOCALE=I18N.lang==="it"?"it-IT":((navigator.languages||[]).find(l=>l.toLowerCase().split("-")[0]===I18N.lang)||I18N.lang);
const fillT=(t,v)=>t.replace(/\{(\d+)\}/g,(m,i)=>i<v.length?v[i]:m);
function T(s,...v){const k=Array.isArray(s)?s.reduce((a,p,i)=>a+"{"+(i-1)+"}"+p):s;return fillT(I18N.ui[k]??k,v);}
const TD_PATTERNS=Object.entries(I18N.data).filter(([k])=>k.includes("{0}")).sort((a,b)=>b[0].replace(/\{\d+\}/g,"").length-a[0].replace(/\{\d+\}/g,"").length)
  .map(([k,t])=>[new RegExp("^"+k.split(/\{\d+\}/).map(x=>x.replace(/[.*+?^${}()|[\]\\]/g,"\\$&")).join("([^]*?)")+"$"),t]);
function TD(s){
  s=String(s??"");if(!s||I18N.lang==="it")return s;if(I18N.data[s]!==undefined)return I18N.data[s];
  if(s.includes(" | "))return s.split(" | ").map(TD).join(" | ");
  for(const [re,t] of TD_PATTERNS){const m=re.exec(s);if(m)return fillT(t,m.slice(1).map(TD));}
  return s;
}
(function translatePage(){  // testi fissi della pagina, prima che arrivi qualunque dato dell'utente
  if(I18N.lang==="it")return;const tr=s=>I18N.ui[s.trim().replace(/\s+/g," ")];
  const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  while(w.nextNode()){const n=w.currentNode;if(n.parentElement.closest("script,style"))continue;const t=tr(n.nodeValue);
    if(t!==undefined)n.nodeValue=n.nodeValue.match(/^\s*/)[0]+t+n.nodeValue.match(/\s*$/)[0];}
  document.querySelectorAll("[title],[placeholder]").forEach(el=>["title","placeholder"].forEach(a=>{const v=el.getAttribute(a),t=v&&tr(v);if(t)el.setAttribute(a,t);}));
})();
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const S={name:null,data:null,filter:"all",search:"",dirty:false,saveTimer:null,job:{since:0,poll:null},lb:{idx:-1,list:[]},mp3total:0,info:{}};
const SLIDERS=[["straighten_deg",T("📐 Raddrizza"),-15,15,0.1,"°"],["adj_shadows",T("🌘 Ombre"),-0.5,1.0,0.01,""],["adj_exposure",T("☀ Esposizione"),-1,1,0.01,""],["adj_contrast",T("◐ Contrasto"),-1,1,0.01,""],["adj_saturation",T("🌈 Saturazione"),-1,1,0.01,""],["adj_temperature",T("🌡 Temperatura"),-1,1,0.01,""],["adj_sharpness",T("🔍 Nitidezza"),0,1,0.01,""],["adj_skin",T("🙂 Ammorbidisci visi"),0,1,0.01,""]];
const EDIT_KEYS=["rotate_deg","straighten_deg","adj_auto","adj_shadows","adj_exposure","adj_contrast","adj_saturation","adj_temperature","adj_sharpness","adj_skin"];

function toast(msg,ms=2600){const t=$("#toast");t.textContent=msg;t.style.display="block";clearTimeout(t._h);t._h=setTimeout(()=>t.style.display="none",ms);}
async function api(path,opts){const r=await fetch(path,opts);const ct=r.headers.get("content-type")||"";const j=ct.includes("json")?await r.json():null;if(!r.ok||(j&&j.ok===false))throw new Error((j&&TD(j.error))||("HTTP "+r.status));return j;}
const post=(p,b)=>api(p,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});
let modalZ=50;  // l'ultima finestra aperta sta sempre sopra alle altre
function openModal(id){const m=$("#"+id);m.style.zIndex=String(++modalZ);m.classList.add("show");}
function closeModal(id){$("#"+id).classList.remove("show");}
const fmtT=s=>{s=Math.max(0,Math.round(s));const m=Math.floor(s/60),x=s%60;return m+":"+String(x).padStart(2,"0");};

// ---------- progetti ----------
function showEmpty(){$("#empty").style.display="block";$("#proj").style.display="none";S.name=null;S.data=null;setSaveState();}
// select: nome del progetto da aprire; senza select resta aperto quello corrente (se e' ancora nella cartella)
async function loadList(select){
  const j=await api("/api/manifests");S.info.workdir=j.workdir;S.info.output_dir=j.output_dir;S.list=j;$("#wd").textContent=j.workdir;
  const sel=$("#projsel");sel.innerHTML=`<option value="">${T("— scegli progetto —")}</option>`;
  j.manifests.forEach(m=>{const o=document.createElement("option");o.value=m.name;o.textContent=`${m.name} — ${m.included}/${m.entries}${m.output_exists?" 🎬":""}`;sel.appendChild(o);});
  const want=select||S.name;
  if(!want||!j.manifests.some(m=>m.name===want)){sel.value="";showEmpty();return j;}
  sel.value=want;$("#empty").style.display="none";
  if(want!==S.name||select)await openProject(want);
  return j;
}
const fmtDate=t=>{try{return new Date(t*1000).toLocaleString(LOCALE,{dateStyle:"medium",timeStyle:"short"});}catch(e){return"";}};
async function openProjects(){
  let j;try{j=await loadList();}catch(e){toast(e.message);return;}
  $("#p-wd").textContent=j.workdir;
  const lg=j.legacy||[];$("#p-legacy").style.display=lg.length?"flex":"none";
  $("#p-legacy").innerHTML=lg.length?`<span class="grow">⚠ ${lg.length===1?T("Un progetto è ancora nella cartella del codice"):T`${lg.length} progetti sono ancora nella cartella del codice`} (<code>${esc(j.code_dir)}</code>): ${lg.map(esc).join(", ")}</span><button class="pri" id="p-migrate">${T("Sposta qui")}</button>`:"";
  if(lg.length)$("#p-migrate").onclick=migrateProjects;
  const last=localStorage.getItem("ms_last");
  $("#p-recent").innerHTML=(j.recent||[]).length>1?`<span class="mute">${T("Recenti:")}</span> `+j.recent.slice(1).map(r=>`<button data-wd="${esc(r)}" title="${esc(r)}">📁 ${esc(r.split(/[\\/]/).filter(Boolean).pop()||r)}</button>`).join(" "):"";
  document.querySelectorAll("#p-recent button[data-wd]").forEach(b=>b.onclick=()=>setWorkdir(b.dataset.wd));
  $("#p-list").innerHTML=j.manifests.length?j.manifests.map(m=>`<div class="pitem${m.name===S.name?" cur":""}" data-n="${esc(m.name)}">
      <div style="font-size:22px">${m.output_exists?"🎬":"🗂"}</div>
      <div class="g"><div class="t">${esc(m.title||m.name)} <span class="mute" style="font-weight:400">${esc(m.name)}</span>${m.name===last&&m.name!==S.name?` <span class="badge">${T("ultimo aperto")}</span>`:""}</div>
      <div class="m">📁 ${esc(m.media_dir||T("(nessuna cartella media)"))}</div>
      <div class="m">${T`${m.included}/${m.entries} nel video • modificato ${esc(fmtDate(m.mtime))}`}</div></div>
      <button class="pri">${T("Apri")}</button></div>`).join("")
    :`<div class="mute" style="padding:12px">${T("Nessun progetto in questa cartella. Cambia cartella oppure crea un nuovo progetto.")}</div>`;
  document.querySelectorAll("#p-list .pitem").forEach(d=>d.onclick=async()=>{closeModal("m-proj");await loadList(d.dataset.n);});
  openModal("m-proj");
}
async function setWorkdir(path,create){
  try{if(S.dirty&&S.name)await save();const r=await post("/api/workdir",{path,create:!!create});S.name=null;S.data=null;S.dirty=false;
    toast(T("Cartella progetti: ")+r.workdir);await openProjects();}catch(e){toast(e.message,4000);}
}
async function openProjectFile(path){
  try{if(S.dirty&&S.name)await save();const r=await post("/api/open-project",{path});S.name=null;closeModal("m-browse");closeModal("m-proj");await loadList(r.name);}
  catch(e){toast(e.message,4000);}
}
$("#btn-projects").onclick=openProjects;
$("#p-chwd").onclick=()=>browse("workdir",null);
$("#p-openfile").onclick=()=>browse("project",null);
$("#p-new").onclick=()=>{closeModal("m-proj");openNew();};
$("#p-roots").onclick=openRoots;
async function migrateProjects(){
  try{const r=await post("/api/migrate",{});toast((r.outputs.length?T`Spostati ${r.moved.length} progetti e ${r.outputs.length} file video in ${r.dst}`:T`Spostati ${r.moved.length} progetti in ${r.dst}`)+(r.errors.length?T(" — errori: ")+r.errors.join("; "):""),6000);await openProjects();}
  catch(e){toast(e.message,5000);}
}
function rootRow(r){return `<div class="row rrow"><input type="text" class="r-name" style="width:130px" placeholder="${T("NOME")}" value="${esc(r.name||"")}"><input type="text" class="r-path grow" placeholder="${T("/percorso/assoluto")}" value="${esc(r.path||"")}">${r.path?(r.exists?'<span class="badge ok">✓</span>':`<span class="badge warn" title="${T("Cartella non trovata su questo PC")}">✗</span>`):""}<button class="r-del" title="${T("Rimuovi")}">🗑</button></div>`;}
function bindRootRows(){document.querySelectorAll("#r-list .r-del").forEach(b=>b.onclick=()=>b.closest(".rrow").remove());}
async function openRoots(){
  try{const j=await api("/api/media-roots");$("#r-list").innerHTML=(j.roots.length?j.roots:[{}]).map(rootRow).join("");bindRootRows();
    const od=j.output_dir;$("#r-output").value=od.path;$("#r-output").disabled=od.env;$("#r-output").nextElementSibling.disabled=od.env;$("#r-outwarn").style.display=od.path&&!od.exists?"":"none";
    $("#r-info").innerHTML=T`Cartella dati (progetti): <code>${esc(j.data_dir)}</code> • cartella del codice: <code>${esc(j.code_dir)}</code>`;openModal("m-roots");}
  catch(e){toast(e.message);}
}
$("#r-add").onclick=()=>{$("#r-list").insertAdjacentHTML("beforeend",rootRow({}));bindRootRows();};
$("#r-save").onclick=async()=>{
  const roots=[...document.querySelectorAll("#r-list .rrow")].map(d=>({name:d.querySelector(".r-name").value.trim(),path:d.querySelector(".r-path").value.trim()}));
  try{if(S.dirty&&S.name)await save();const body={roots};if(!$("#r-output").disabled)body.output_dir=$("#r-output").value.trim();
    const r=await post("/api/media-roots",body);S.info.output_dir=r.output_dir.path;closeModal("m-roots");toast(T("Radici media salvate"));if(S.name)await openProject(S.name);}catch(e){toast(e.message,5000);}
};
async function openProject(name){
  if(S.dirty&&S.name)await save();
  const r=await fetch("/api/manifest?name="+encodeURIComponent(name));if(!r.ok){toast(T("Progetto non leggibile"));return;}
  S.data=await r.json();S.name=name;S.dirty=false;try{localStorage.setItem("ms_last",name);}catch(e){}
  S.data.entries=S.data.entries||[];S.data.options=S.data.options||{};
  $("#proj").style.display="block";
  $("#f-media").value=S.data.media_dir||"";$("#f-music").value=S.data.music_dir||"";$("#f-output").value=S.data.output||"";
  const L=S.data._local||{};const mw=$("#f-mwarn");
  if(S.data.media_dir&&L.media_dir_exists===false){mw.textContent=T("⚠ non trovata su questo PC");mw.style.display="";}
  else if(L.missing){mw.textContent=T`⚠ ${L.missing}/${L.media} file non trovati`;mw.style.display="";}
  else mw.style.display="none";
  $("#f-title").value=S.data.title||"";$("#f-subtitle").value=S.data.subtitle||"";
  $("#f-place").value=opt("place_detail","localita");placeExample();
  $("#f-vsharp").value=opt("video_sharpness","normale");
  $("#f-format").value=S.preview&&S.preview.name===name?S.preview.format:opt("output_format","")||RES_FORMAT[opt("resolution","")]||"1080p";formatInfo();
  $("#f-rec").checked=opt("recursive",true)!==false;$("#f-noraw").checked=!opt("include_raw",false);
  $("#btn-fit").textContent=T`⏱ Adatta foto MP3 (${opt("min_photo_dur",3)}-${opt("max_photo_dur",5)}s)`;
  render();checkOutput();mp3Duration();setSaveState();
}
const opt=(k,d)=>{const v=S.data&&S.data.options?S.data.options[k]:undefined;return v===undefined||v===null||v===""?d:v;};
function markDirty(){S.dirty=true;setSaveState();clearTimeout(S.saveTimer);S.saveTimer=setTimeout(save,1200);}
function setSaveState(){$("#savestate").textContent=S.dirty?T("● modifiche non salvate"):(S.name?T("✓ salvato"):"");}
async function save(){
  if(!S.name||!S.data)return;clearTimeout(S.saveTimer);
  S.data.title=$("#f-title").value;S.data.subtitle=$("#f-subtitle").value;S.data.music_dir=$("#f-music").value.trim();S.data.output=$("#f-output").value.trim();
  try{await post("/api/manifest",{name:S.name,data:S.data});S.dirty=false;setSaveState();}catch(e){toast(T("Errore salvataggio: ")+e.message);}
}
["f-title","f-subtitle"].forEach(id=>$("#"+id).addEventListener("input",markDirty));
function placeLabel(e,d){const loc=e.location_name||"";if(!d||d==="localita"||e.kind==="map"||(e.user_edits||[]).includes("location_name")||loc.startsWith("In navigazione")||!e.city_name)return loc;
  const same=(a,b)=>a&&b&&a.trim().toLowerCase()===b.trim().toLowerCase();const c=e.city_name,p=e.country||"";if(d==="paese")return p||c;
  const parts=(d==="quartiere"&&e.district&&!same(e.district,c))?[e.district]:[];parts.push(c);if(p&&!same(p,c))parts.push(p);return parts.join(", ");}
const FORMAT_LABEL={"1080p":"1080p","2k":"2K","4k":"4K",youtube:"YouTube"},RES_FORMAT={"2560x1440":"2k","3840x2160":"4k"},PREVIEW_MODE={"360p":"preview360","720p":"preview"};
const renderTitle=()=>{const f=$("#f-format").value;return PREVIEW_MODE[f]?T`Anteprima ${f}`:T`Render ${FORMAT_LABEL[f]}`;};
function formatInfo(){const f=$("#f-format").value;
  $("#f-format").title=PREVIEW_MODE[f]?T("anteprima veloce a 15 fps, salvata in un file separato"):f==="youtube"?T("impostazioni consigliate da YouTube: il file è molto grande e il render è lento"):f==="4k"?T("render molto più lento e file più grande del 1080p"):f==="2k"?T("render più lento e file più grande del 1080p"):T("Formato del video finale");}
// il formato finale si salva nel progetto; l'anteprima vale solo finche' la pagina resta aperta
$("#f-format").addEventListener("change",()=>{formatInfo();if(!S.data)return;const f=$("#f-format").value;
  if(PREVIEW_MODE[f]){S.preview={name:S.name,format:f};return;}
  S.preview=null;S.data.options=S.data.options||{};S.data.options.output_format=f;markDirty();});
function placeExample(){const e=(S.data.entries||[]).find(x=>x.kind!=="map"&&x.city_name&&(x.location_name||"").includes(" • "))||(S.data.entries||[]).find(x=>x.kind!=="map"&&x.city_name);$("#place-ex").textContent=e?T("es. ")+placeLabel(e,$("#f-place").value):"";}
$("#f-place").addEventListener("change",()=>{S.data.options=S.data.options||{};S.data.options.place_detail=$("#f-place").value;placeExample();markDirty();});
$("#f-vsharp").addEventListener("change",()=>{S.data.options=S.data.options||{};S.data.options.video_sharpness=$("#f-vsharp").value;markDirty();});
$("#f-music").addEventListener("change",()=>{markDirty();mp3Duration();});
$("#f-output").addEventListener("input",()=>{markDirty();clearTimeout(S._oc);S._oc=setTimeout(checkOutput,350);});
$("#projsel").addEventListener("change",e=>{if(e.target.value)loadList(e.target.value);else openProjects();});
$("#btn-save").onclick=save;

// ---------- output / mp3 ----------
async function checkOutput(inputId="f-output",badgeId="outbadge",btnId="btn-openmp4"){
  const v=$("#"+inputId).value.trim();const b=$("#"+badgeId);const btn=btnId?$("#"+btnId):null;
  if(!v){b.textContent="–";b.className="badge";if(btn)btn.style.display="none";return null;}
  try{const j=await api("/api/check-output?path="+encodeURIComponent(v));
    if(j.exists){b.textContent=T`⚠ Esiste già (${j.size_mb} MB)`;b.className="badge warn";if(btn){btn.style.display="";btn.onclick=()=>showVideo(j.path);}}
    else{b.textContent=T("✓ Nuovo file");b.className="badge ok";if(btn)btn.style.display="none";}
    return j;}catch(e){b.textContent="?";return null;}
}
async function mp3Duration(){
  const d=$("#f-music").value.trim();const b=$("#mp3info");
  if(!d){b.textContent=T("nessun MP3");S.mp3total=0;estimate();return;}
  b.textContent="⏳";
  try{const j=await api("/api/mp3-duration?dir="+encodeURIComponent(d));S.mp3total=j.total;b.textContent=`${j.count} MP3 • ${fmtT(j.total)}`;b.title=j.files.map(f=>f.name+" "+fmtT(f.duration)).join("\n");}
  catch(e){b.textContent=T("errore");S.mp3total=0;}
  estimate();
}
function timelineDur(){
  const inc=S.data.entries.filter(inVideo);const durs=[4,...inc.map(e=>+e.duration||(e.kind==="map"?4:4)),4];
  let tot=0;durs.forEach((d,i)=>{tot+=d;if(i>0)tot-=Math.min(0.8,0.4*durs[i-1],0.4*d);});return tot;
}
function estimate(){
  if(!S.data)return;const t=timelineDur();const inc=S.data.entries.filter(inVideo);
  const np=inc.filter(e=>e.kind==="photo").length,nv=inc.filter(e=>e.kind==="video").length,nm=inc.filter(e=>e.kind==="map").length;
  let s=T`Video ≈ ${fmtT(t)} • ${np} foto, ${nv} video, ${nm} mappe`;
  if(S.mp3total>0){const d=t-S.mp3total;s+=T` • musica ${fmtT(S.mp3total)} (${d>=0?"+":"−"}${fmtT(Math.abs(d))})`;}
  $("#estimate").textContent=s;
}
$("#btn-fit").onclick=()=>{
  if(!S.mp3total){toast(T("Imposta prima una cartella MP3 valida"));return;}
  const mn=+opt("min_photo_dur",3),mx=+opt("max_photo_dur",5);
  const inc=S.data.entries.filter(inVideo),ph=inc.filter(e=>e.kind==="photo");if(!ph.length)return;
  const other=inc.filter(e=>e.kind!=="photo");const fixed=8+other.reduce((a,e)=>a+(+e.duration||4),0);
  const nseg=inc.length+2;let per=(S.mp3total-fixed+(nseg-1)*0.8)/ph.length;
  const clamped=Math.min(mx,Math.max(mn,per));
  ph.forEach(e=>{e.duration=Math.round(clamped*100)/100;addEdit(e,"duration");});
  markDirty();render();
  toast(per<mn?T`Troppe foto: ${clamped}s ciascuna, il video supera la musica. Escludi qualche foto.`:(per>mx?T`Poche foto: ${clamped}s ciascuna, la musica sfumerà alla fine.`:T`Foto a ${clamped.toFixed(2)}s: durata allineata agli MP3.`),4500);
};

// ---------- griglia ----------
const hasCrop=e=>Array.isArray(e.crop_rect)&&e.crop_rect.length===4;
const isEdited=e=>e.rotate_deg||hasCrop(e)||Math.abs(e.straighten_deg-(e.auto_tilt_deg||0))>0.01||e.adj_auto===true||e.adj_auto===false||["adj_shadows","adj_exposure","adj_contrast","adj_saturation","adj_temperature","adj_sharpness","adj_skin"].some(k=>Math.abs(+e[k]||0)>0.001)||(e.user_edits||[]).length>0;
function placeHtml(e){if(!e.city_name)return"";const t=(e.district?e.district+", ":"")+e.city_name;
  if(e.location_source==="dedotto_tempo")return `<span title="${T("Luogo dedotto da un altro media vicino nel tempo (questo file non ha GPS)")}">≈ ${esc(t)}</span>`;
  return `<span title="${esc([e.subdivision,e.device,e.gps_accuracy_m?T`precisione GPS ±${Math.round(e.gps_accuracy_m)} m`:""].filter(Boolean).join(" • "))}">${esc(t)}</span>`;}
const FILTERS=[["all",T("Tutti"),e=>true],["in",T("Nel video"),e=>inVideo(e)],["out",T("Escluse"),e=>!inVideo(e)],["flt",T("Fuori filtro"),e=>!!filterReason(e)],["smile",T("Sorrisi"),e=>e.smile_score>=0.5],["animal",T("Animali"),e=>e.animal_prob>=0.4],["mod",T("Modificate"),isEdited],["video","Video",e=>e.kind==="video"],["map",T("Mappe"),e=>e.kind==="map"],["note",T("Note"),e=>!!(e.note||"").trim()],["time",T("Orario corretto"),e=>timeCorrected(e)]];
// con il filtro media attivo ogni vista mostra solo cio' che rientra nel filtro; il resto sta in "Fuori filtro"
const inView=(k,f)=>e=>f(e)&&(k==="flt"||(!filterReason(e)&&!filterOrphan(e)));
function visible(){
  const [k,,fn]=FILTERS.find(x=>x[0]===S.filter),f=inView(k,fn);const q=S.search.toLowerCase();
  return S.data.entries.filter(e=>f(e)&&(!q||[e.rel_path,e.location_name,e.note,e.ai_note,TD(e.note),TD(e.ai_note),e.city_name].join(" ").toLowerCase().includes(q)));
}
function renderFilters(){
  updFilterBtn();
  $("#filters").innerHTML=FILTERS.filter(([k])=>k!=="flt"||filterActive(S.data.media_filter)||S.filter==="flt").map(([k,l,f])=>`<button data-f="${k}" class="${S.filter===k?"on":""}">${k==="all"&&S._flt?T("Nel filtro"):l}<span class="cnt">${S.data.entries.filter(inView(k,f)).length}</span></button>`).join("");
  document.querySelectorAll("#filters button").forEach(b=>b.onclick=()=>{S.filter=b.dataset.f;render();});
}
function editQuery(e,orig){
  if(orig)return "&orig=1";const p=new URLSearchParams();
  EDIT_KEYS.forEach(k=>p.set(k,k==="adj_auto"?String(e.adj_auto):String(e[k]??0)));p.set("is_v1",e.is_v1?"1":"0");
  if(hasCrop(e))p.set("crop_rect",e.crop_rect.join(","));return "&"+p.toString();
}
const thumbUrl=(e,size,orig)=>"/api/thumb?path="+encodeURIComponent(e.path)+"&size="+size+(e.file_mtime?"&v="+e.file_mtime:"")+(e.kind==="photo"?editQuery(e,orig):"&t="+((+e.video_start||0)+0.5).toFixed(1)+(+e.rotate_deg?"&rotate_deg="+e.rotate_deg:""));
function noteHtml(e){
  const parts=[];if(e.note)parts.push(e.note);if(e.ai_note&&!(e.note||"").includes(e.ai_note))parts.push(e.ai_note);
  const forced=(e.note||"").startsWith("✓ Forzata");const why=e.include?filterReason(e):"";
  return `<div class="note ${forced?"forced":""}">${why?`<span class="flt">⛔ ${esc(TD(why))}</span>${parts.length?" • ":""}`:""}${esc(parts.map(TD).join(" • "))}</div>`;
}
function cardHtml(e,i){
  const tags=[];if(e.kind==="video")tags.push(`🎬 ${(+e.duration||0).toFixed(1)}s`);if(e.kind==="map")tags.push(e.map_manual?T("🗺 mappa (tua)"):T("🗺 mappa"));
  if(e.smile_score>=0.5)tags.push(`😊 ${e.smile_score.toFixed(2)}`);if(e.animal_prob>=0.4)tags.push(`🐾 ${e.animal_prob.toFixed(2)}`);
  if(e.face_count)tags.push(`👤${e.face_count}`);if(e.is_v1)tags.push("v1");if(isEdited(e)&&e.kind==="photo")tags.push("✎");if(e.kind==="video"&&+e.rotate_deg)tags.push(`↻ ${e.rotate_deg}°`);
  const why=filterReason(e);
  const bar=why&&e.include?`<div class="bar flt" title="${T`Fuori filtro: ${esc(TD(why))}`}">⛔ ${T("FUORI FILTRO")} <button data-act="toggle" title="${T("Mettilo nel video anche se il filtro lo esclude")}">${T("+ Forza")}</button></div>`
    :e.include?`<div class="bar in">${T("✓ NEL VIDEO")}${e.filter_override&&filterActive(S.data.media_filter)?T(" (forzata)"):""} <button data-act="toggle">${T("Escludi")}</button></div>`:`<div class="bar out">${T("✕ ESCLUSA")} <button data-act="toggle">${T("+ Forza nel video")}</button></div>`;
  const th=e.kind==="map"?`<div class="mapth" style="position:relative"><div style="font-size:28px">🗺</div><div>${esc(e.location_name)}</div><div class="mute">${esc(Math.round(e.distance_km||0).toLocaleString(LOCALE))} km</div>${mapPreviewUrl(e)?`<img class="mapimg" loading="lazy" src="${mapPreviewUrl(e,480)}" alt="" onerror="this.remove()">`:""}</div>`:`<img loading="lazy" src="${thumbUrl(e,360)}" alt="">`;
  return `<div class="card ${inVideo(e)?"":"excl"}" data-i="${i}">${bar}<div class="th" data-act="open">${th}<div class="tags">${tags.map(t=>`<span>${esc(t)}</span>`).join("")}</div></div>
  <div class="body"><div class="name" title="${esc(e.path)}">${esc(e.rel_path||e.location_name)} ${e.timestamp?"• "+(timeCorrected(e)?`<span title="${T`Orario corretto (originale: ${esc((e.timestamp_orig||"").replace("T"," "))})`}">🕒 </span>`:"")+esc(e.timestamp.replace("T"," ").slice(0,16)):""}</div>
  <input type="text" class="loc" data-act="loc" value="${esc(e.location_name)}" placeholder="${T("📍 Località")}">
  <div class="meta">⏱ <input type="number" step="0.5" min="0.5" max="60" data-act="dur" value="${(+e.duration||0).toFixed(2)}"> s <button class="addmap" data-act="addmap" title="${T("Inserisci una mappa subito dopo questo elemento (tra questo e il successivo)")}">🗺＋</button><span style="flex:1"></span>${placeHtml(e)}</div>${noteHtml(e)}</div></div>`;
}
function render(){
  if(!S.data)return;syncFilterCache();renderFilters();estimate();
  const vis=visible();const idx=new Map(S.data.entries.map((e,i)=>[e,i]));
  $("#grid").innerHTML=vis.map(e=>cardHtml(e,idx.get(e))).join("")||`<div class="mute">${T("Nessun elemento per questo filtro.")}</div>`;
  $("#bulk-in").textContent=T`✓ Includi mostrati (${vis.length})`;$("#bulk-out").textContent=T`✕ Escludi mostrati (${vis.length})`;
}
function addEdit(e,f){e.user_edits=e.user_edits||[];if(!e.user_edits.includes(f))e.user_edits.push(f);}
function setInclude(e,inc,override=true){
  const why=filterReason(e);
  if(inc&&e.include&&why&&override){e.filter_override=true;addEdit(e,"filter_override");addEdit(e,"note");e.note=`✓ Forzata nel video (fuori filtro: ${why})`;return;}
  if(!inc&&e.filter_override){e.filter_override=false;addEdit(e,"filter_override");}
  if(e.include===inc)return;e.include=inc;addEdit(e,"include");addEdit(e,"note");
  if(inc){const before=e.ai_note||"esclusa";e.note=`✓ Forzata nel video (prima: ${before})`;if(override&&filterReason(e)){e.filter_override=true;addEdit(e,"filter_override");}}
  else{e.note="✕ Esclusa dall'utente";}
}
$("#grid").addEventListener("click",ev=>{
  const card=ev.target.closest(".card");if(!card)return;const e=S.data.entries[+card.dataset.i];const act=ev.target.closest("[data-act]");if(!act)return;
  if(act.dataset.act==="toggle"){setInclude(e,!inVideo(e));markDirty();render();}
  else if(act.dataset.act==="open"){openLB(e);}
  else if(act.dataset.act==="addmap"){insertMapAfter(e);}
});
$("#grid").addEventListener("change",ev=>{
  const card=ev.target.closest(".card");if(!card)return;const e=S.data.entries[+card.dataset.i];
  if(ev.target.dataset.act==="loc"){e.location_name=ev.target.value;addEdit(e,"location_name");markDirty();}
  if(ev.target.dataset.act==="dur"){const v=Math.max(0.5,Math.min(60,+ev.target.value||0));e.duration=v;addEdit(e,"duration");markDirty();estimate();}
});
$("#search").addEventListener("input",ev=>{S.search=ev.target.value;clearTimeout(S._st);S._st=setTimeout(render,180);});
$("#bulk-in").onclick=()=>{const ov=S.filter==="flt";visible().forEach(e=>setInclude(e,true,ov));markDirty();render();};
$("#bulk-out").onclick=()=>{visible().forEach(e=>setInclude(e,false));markDirty();render();};
$("#bulk-dur-btn").onclick=()=>{const v=+$("#bulk-dur").value;if(!(v>0))return;visible().filter(e=>e.kind!=="video").forEach(e=>{e.duration=v;addEdit(e,"duration");});markDirty();render();};

// ---------- mappe inserite dall'utente ----------
const hasLL=e=>e&&e.kind!=="map"&&e.lat!=null&&e.lon!=null&&isFinite(+e.lat)&&isFinite(+e.lon);
function haversineKm(a,b){const R=6371,r=Math.PI/180,dl=(b.lat-a.lat)*r,dn=(b.lon-a.lon)*r;
  const h=Math.sin(dl/2)**2+Math.cos(a.lat*r)*Math.cos(b.lat*r)*Math.sin(dn/2)**2;return 2*R*Math.asin(Math.min(1,Math.sqrt(h)));}
function placeKey(e){return (e.city_name||e.location_name||"").trim();}
function tripPlaces(){
  // luoghi del viaggio (per citta'), in ordine di apparizione, con coordinate medie + luoghi aggiunti a mano
  const m=new Map();
  S.data.entries.forEach(e=>{if(!hasLL(e))return;const k=placeKey(e);if(!k)return;
    if(!m.has(k))m.set(k,{name:k,country:e.country||"",lat:0,lon:0,n:0});const p=m.get(k);p.lat+=+e.lat;p.lon+=+e.lon;p.n++;});
  const out=[...m.values()].map(p=>({name:p.name,country:p.country,lat:+(p.lat/p.n).toFixed(5),lon:+(p.lon/p.n).toFixed(5)}));
  (S.data.custom_places||[]).forEach(p=>{if(!out.some(o=>o.name===p.name))out.push(p);});
  S.data.entries.forEach(e=>{if(e.kind==="map")[e.map_from,e.map_to].forEach(p=>{if(p&&p.name&&!out.some(o=>o.name===p.name))out.push(p);});});
  return out;
}
function placeNear(i,dir){
  // luogo dell'elemento i, o del piu' vicino con coordinate nella direzione dir (-1 indietro, +1 avanti)
  const L=S.data.entries;const pl=tripPlaces();
  for(let k=0;k<2;k++){const d=k?-dir:dir;for(let j=i;j>=0&&j<L.length;j+=d){const e=L[j];if(hasLL(e)&&placeKey(e)){const p=pl.find(x=>x.name===placeKey(e));if(p)return p;}}}
  return pl[0]||null;
}
function mapLabel(a,b){return !a||!b||a.name===b.name?((a||b||{}).name||"Mappa"):`${a.name} → ${b.name}`;}
function setMapEnds(m,a,b){
  m.map_from=a?{name:a.name,lat:a.lat,lon:a.lon,country:a.country||""}:null;m.map_to=b?{name:b.name,lat:b.lat,lon:b.lon,country:b.country||""}:null;
  m.distance_km=a&&b?Math.round(haversineKm(a,b)*10)/10:0;
  if(!(m.user_edits||[]).includes("location_name"))m.location_name=mapLabel(a,b);
  m.city_name=(b||a||{}).name||"";m.country=(b||a||{}).country||"";
}
function insertMapAfter(e){
  if(!S.data.entries.some(hasLL)){toast(T("Nessuna foto o video con posizione GPS: aggiungi prima un luogo dal pannello della mappa."),5000);}
  const L=S.data.entries;const i=L.indexOf(e);let j=i+1;while(j<L.length&&L[j].kind==="map")j++;
  const next=L[j]||null;
  const m={id:"mapu_"+Date.now().toString(36)+Math.random().toString(36).slice(2,6),kind:"map",path:"",rel_path:"",include:true,
    duration:4,map_manual:true,timestamp:(next&&next.timestamp)||e.timestamp||null,note:"",ai_note:"Mappa inserita a mano",user_edits:[]};
  const a=e.kind==="map"?(e.map_to||placeNear(i,-1)):placeNear(i,-1);const b=next?placeNear(j,1):a;
  setMapEnds(m,a,b);L.splice(i+1,0,m);markDirty();
  if(S.filter!=="all"&&S.filter!=="in"&&S.filter!=="map")S.filter="all";
  render();openLB(m);toast(T("Mappa inserita: scegli partenza e arrivo nel pannello a destra."),4000);
}
function mapPreviewUrl(m,w){
  const a=m.map_from||m.map_to,b=m.map_to||m.map_from;if(!a||!b||a.lat==null||b.lat==null)return "";
  const p=new URLSearchParams({fn:a.name||"",fa:a.lat,fo:a.lon,tn:b.name||"",ta:b.lat,to:b.lon,title:(m.user_edits||[]).includes("location_name")?(m.location_name||""):"",w:w||640});
  return "/api/map-preview?"+p.toString();
}
function showMapPreview(m){
  const d=$("#lb-view .mapth");if(!d)return;const u=mapPreviewUrl(m,1280);if(!u)return;
  const img=document.createElement("img");img.className="mapimg";img.onload=()=>{d.innerHTML="";d.appendChild(img);d.style.padding="0";};img.src=u;
}
function syncMapPanel(m){
  const pl=tripPlaces();const opt=(sel)=>pl.map(p=>`<option value="${esc(p.name)}"${sel&&sel.name===p.name?" selected":""}>${esc(p.name)}${p.country&&p.country!==p.name?" ("+esc(p.country)+")":""}</option>`).join("");
  $("#mp-from").innerHTML=opt(m.map_from);$("#mp-to").innerHTML=opt(m.map_to);
  $("#mp-title").value=(m.user_edits||[]).includes("location_name")?(m.location_name||""):"";
  $("#mp-kind").textContent=m.map_manual?T("inserita da te"):T("automatica tra due tappe");
  $("#mp-del").textContent=m.map_manual?T("🗑 Elimina questa mappa"):T("✕ Togli dal video (le mappe automatiche si escludono)");
}
function mapChanged(m){markDirty();showLB();}
$("#mp-from").onchange=()=>{const m=curLB();if(!m||m.kind!=="map")return;const pl=tripPlaces();setMapEnds(m,pl.find(p=>p.name===$("#mp-from").value),pl.find(p=>p.name===$("#mp-to").value)||m.map_to);addEdit(m,"map_from");addEdit(m,"map_to");addEdit(m,"distance_km");mapChanged(m);};
$("#mp-to").onchange=()=>{const m=curLB();if(!m||m.kind!=="map")return;const pl=tripPlaces();setMapEnds(m,pl.find(p=>p.name===$("#mp-from").value)||m.map_from,pl.find(p=>p.name===$("#mp-to").value));addEdit(m,"map_from");addEdit(m,"map_to");addEdit(m,"distance_km");mapChanged(m);};
$("#mp-title").onchange=()=>{const m=curLB();if(!m||m.kind!=="map")return;const v=$("#mp-title").value.trim();
  if(v){m.location_name=v;addEdit(m,"location_name");}else{m.user_edits=(m.user_edits||[]).filter(f=>f!=="location_name");m.location_name=mapLabel(m.map_from,m.map_to);}mapChanged(m);};
$("#mp-oadd").onclick=()=>{
  const name=$("#mp-oname").value.trim();const mm=$("#mp-ocoord").value.trim().match(/^(-?\d+(?:[.,]\d+)?)\s*[,; ]\s*(-?\d+(?:[.,]\d+)?)$/);
  if(!name||!mm){toast(T("Scrivi un nome e le coordinate come “46.5286, 10.4533”."));return;}
  const lat=+mm[1].replace(",","."),lon=+mm[2].replace(",",".");if(Math.abs(lat)>90||Math.abs(lon)>180){toast(T("Coordinate fuori scala."));return;}
  S.data.custom_places=(S.data.custom_places||[]).filter(p=>p.name!==name);S.data.custom_places.push({name,lat,lon,country:""});
  $("#mp-oname").value="";$("#mp-ocoord").value="";$("#mp-other").open=false;markDirty();const m=curLB();if(m&&m.kind==="map")syncMapPanel(m);
  toast(T`“${name}” aggiunto: ora puoi sceglierlo come partenza o arrivo.`);
};
$("#mp-del").onclick=()=>{
  const m=curLB();if(!m||m.kind!=="map")return;
  if(!m.map_manual){setInclude(m,false);markDirty();syncLB();return;}
  S.data.entries=S.data.entries.filter(x=>x!==m);markDirty();closeLB();toast(T("Mappa eliminata."));
};

// ---------- lightbox + editor ----------
function buildSliders(){
  $("#sliders").innerHTML=SLIDERS.map(([k,l,mn,mx,st,u])=>`<div class="sl"><div class="h"><span>${l}</span><span id="v-${k}"></span></div><input type="range" id="s-${k}" min="${mn}" max="${mx}" step="${st}" data-k="${k}"></div>`).join("");
  SLIDERS.forEach(([k,,,,,u])=>{const s=$("#s-"+k);
    s.addEventListener("input",()=>{const e=curLB();if(!e)return;e[k]=+s.value;addEdit(e,k);$("#v-"+k).textContent=(+s.value).toFixed(k==="straighten_deg"?1:2)+u;lbPreviewSoon();markDirty();if(k==="adj_skin")syncFaces(e);});
    s.addEventListener("dblclick",()=>{const e=curLB();if(!e)return;e[k]=0;addEdit(e,k);syncLB();lbPreviewSoon();markDirty();});});
}
const curLB=()=>S.lb.list[S.lb.idx];
function openLB(e){S.lb.list=visible();S.lb.idx=S.lb.list.indexOf(e);if(S.lb.idx<0){S.lb.list=[e];S.lb.idx=0;}openModal("lightbox");showLB();}
function closeLB(){endCrop(false);closeModal("lightbox");const v=$("#lb-view video");if(v)v.pause();render();}
function showLB(){
  endCrop(false);const e=curLB();if(!e)return;const view=$("#lb-view");view.querySelectorAll("img,video,.mapth,.vrot").forEach(n=>n.remove());
  if(e.kind==="photo"){const img=document.createElement("img");img.id="lb-img";img.src=thumbUrl(e,1600);img.onload=()=>$("#lb-spin").style.display="none";view.prepend(img);$("#lb-spin").style.display="block";}
  else if(e.kind==="video"){const v=document.createElement("video");v.controls=true;v.autoplay=true;v.src="/api/video?path="+encodeURIComponent(e.path)+(e.file_mtime?"&v="+e.file_mtime:"")+"#t="+(+e.video_start||0);
    v.addEventListener("loadedmetadata",layoutVideo);v.addEventListener("timeupdate",()=>{if(v.duration)$("#v-seek").value=v.currentTime/v.duration;});
    const box=document.createElement("div");box.append(v);view.prepend(box);layoutVideo();}
  else{const d=document.createElement("div");d.className="mapth";d.style.minHeight="50vh";d.innerHTML=`<div style="font-size:48px">🗺</div><div>${esc(e.location_name)}</div><div>${Math.round(e.distance_km||0).toLocaleString(LOCALE)} km</div>`;view.prepend(d);showMapPreview(e);}
  $("#lb-map").style.display=e.kind==="map"?"flex":"none";if(e.kind==="map")syncMapPanel(e);
  $("#lb-edit").style.display=e.kind==="photo"?"block":"none";$("#lb-vedit").style.display=e.kind==="video"?"block":"none";$("#lb-time").style.display=e.kind==="map"?"none":"flex";syncLB();
}
// video ruotato: il browser gira il riquadro, quindi i comandi del lettore (che girerebbero con lui) vanno nel pannello a lato
function layoutVideo(){
  const e=curLB(),v=$("#lb-view video");if(!e||!v)return;const box=v.parentElement,rot=+e.rotate_deg||0;
  v.controls=!rot;$("#v-bar").style.display=rot?"flex":"none";box.className=rot?"vrot":"";
  if(!rot||!v.videoWidth){box.style.cssText=v.style.cssText="";return;}
  const side=rot%180!==0,w=side?v.videoHeight:v.videoWidth,h=side?v.videoWidth:v.videoHeight;
  const k=Math.min(1,$("#lb-view").clientWidth/w,innerHeight*0.78/h);
  box.style.width=w*k+"px";box.style.height=h*k+"px";
  v.style.width=v.videoWidth*k+"px";v.style.height=v.videoHeight*k+"px";v.style.transform=`translate(-50%,-50%) rotate(${rot}deg)`;
}
window.addEventListener("resize",layoutVideo);
function rotateVideo(d){const e=curLB();if(!e||e.kind!=="video")return;e.rotate_deg=((+e.rotate_deg||0)+d)%360;addEdit(e,"rotate_deg");layoutVideo();markDirty();}
$("#v-rl").onclick=()=>rotateVideo(270);$("#v-rr").onclick=()=>rotateVideo(90);
$("#v-play").onclick=()=>{const v=$("#lb-view video");if(v)v.paused?v.play():v.pause();};
$("#v-seek").oninput=ev=>{const v=$("#lb-view video");if(v&&v.duration)v.currentTime=ev.target.value*v.duration;};
function syncLB(){
  const e=curLB();if(!e)return;syncFilterCache();$("#lb-name").textContent=(e.rel_path||e.location_name)+`  (${S.lb.idx+1}/${S.lb.list.length})`;
  const why=filterReason(e);
  const inc=inVideo(e),ib=$("#lb-inc"),is=$("#lb-incside");
  ib.className=inc?"on":why&&e.include?"flt":"off";ib.textContent=inc?T("✓ Nel video"):why&&e.include?T("⛔ Fuori filtro"):T("✕ Esclusa");
  is.className="grow "+(inc?"on":"off");is.textContent=inc?T("✕ Escludi dal video"):why&&e.include?T("＋ Forza nel video"):T("＋ Includi nel video");
  $("#lb-status").innerHTML=why&&e.include?`<span class="badge warn" title="${esc(TD(why))}">⛔ ${T("FUORI FILTRO")}: ${esc(TD(why))}</span>`:e.include?`<span class="badge ok">${T("✓ NEL VIDEO")}</span>`:`<span class="badge warn">${T("✕ ESCLUSA")}</span>`;
  $("#lb-info").innerHTML=esc([e.location_name,e.timestamp&&e.timestamp.replace("T"," "),e.kind!=="map"?"📷 "+(e.device||e._dev||T("fotocamera: …")):"",e.kind==="photo"?T`qualità ${(+e.quality_score||0).toFixed(2)} • nitidezza ${(+e.sharpness||0).toFixed(2)} • esposizione ${(+e.exposure||0).toFixed(2)}`:"",e.face_count?T`volti ${e.face_count} • sorriso ${(+e.smile_score).toFixed(2)}`:"",e.animal_prob>=0.2?T`animale ${(+e.animal_prob).toFixed(2)}`:"",e.auto_tilt_deg?T`inclinazione stimata ${(+e.auto_tilt_deg).toFixed(1)}°`:"",TD(e.ai_note),TD(e.note)].filter(Boolean).join("\n")).replace(/\n/g,"<br>");
  if(e.kind!=="map"&&!e.device&&e._dev===undefined){e._dev="";api("/api/camera?path="+encodeURIComponent(e.path)).then(j=>{e._dev=j.device||T("fotocamera sconosciuta");if(curLB()===e)syncLB();}).catch(()=>{e._dev=T("fotocamera sconosciuta");});}
  syncTime(e);
  if(e.kind!=="photo")return;
  SLIDERS.forEach(([k,,,,,u])=>{$("#s-"+k).value=+e[k]||0;$("#v-"+k).textContent=(+e[k]||0).toFixed(k==="straighten_deg"?1:2)+u;});
  syncFaces(e);
  $("#e-cropinfo").textContent=hasCrop(e)?T("ritaglio attivo"):"";$("#e-crop").classList.toggle("pri",hasCrop(e));
  $("#e-auto").classList.toggle("pri",e.adj_auto===true);$("#e-noauto").checked=e.adj_auto===false;
}
// il cursore dei visi non fa nulla se nella foto non ce ne sono di abbastanza grandi: meglio dirlo
function syncFaces(e){
  const box=$("#e-faces");clearTimeout(S._fc);box.textContent="";if(!(+e.adj_skin>0))return;
  const key=[e.path,e.file_mtime,e.rotate_deg,e.straighten_deg,e.crop_rect].join("|");
  const show=n=>{box.textContent=n===null?T("Rilevatore di visi non disponibile: serve internet la prima volta."):n?"":T("Nessun viso abbastanza grande da ammorbidire in questa foto.");};
  if(S._faces&&S._faces.key===key)return show(S._faces.n);
  S._fc=setTimeout(()=>api("/api/faces?path="+encodeURIComponent(e.path)+editQuery(e)).then(j=>{S._faces={key,n:j.faces};if(curLB()===e&&+e.adj_skin>0)show(j.faces);}).catch(()=>{}),300);
}
function lbPreviewSoon(){clearTimeout(S._lp);S._lp=setTimeout(()=>{const e=curLB();const img=$("#lb-img");if(!e||!img)return;$("#lb-spin").style.display="block";img.src=thumbUrl(e,1600)+(S.crop?"&nocrop=1":"");},140);}
function lbEdit(fn){const e=curLB();if(!e||e.kind!=="photo")return;fn(e);syncLB();lbPreviewSoon();markDirty();}
function dropCropOnRotate(e){if(hasCrop(e)){e.crop_rect=null;addEdit(e,"crop_rect");toast(T("Ritaglio rimosso: dopo la rotazione rifallo con ✂ Ritaglia."),4500);}}
$("#e-rl").onclick=()=>lbEdit(e=>{e.rotate_deg=((+e.rotate_deg||0)+270)%360;addEdit(e,"rotate_deg");dropCropOnRotate(e);});
$("#e-rr").onclick=()=>lbEdit(e=>{e.rotate_deg=((+e.rotate_deg||0)+90)%360;addEdit(e,"rotate_deg");dropCropOnRotate(e);});
$("#e-auto").onclick=()=>lbEdit(e=>{e.adj_auto=e.adj_auto===true?null:true;addEdit(e,"adj_auto");});
$("#e-noauto").onchange=ev=>lbEdit(e=>{e.adj_auto=ev.target.checked?false:null;addEdit(e,"adj_auto");});
$("#e-reset").onclick=()=>lbEdit(e=>{e.rotate_deg=0;e.straighten_deg=0;e.adj_auto=null;["adj_shadows","adj_exposure","adj_contrast","adj_saturation","adj_temperature","adj_sharpness","adj_skin"].forEach(k=>e[k]=0);EDIT_KEYS.forEach(k=>addEdit(e,k));e.crop_rect=null;addEdit(e,"crop_rect");});
const origBtn=$("#e-orig");
const showOrig=on=>{const e=curLB(),img=$("#lb-img");if(e&&img)img.src=thumbUrl(e,1600,on);};
origBtn.addEventListener("mousedown",()=>showOrig(true));origBtn.addEventListener("touchstart",ev=>{ev.preventDefault();showOrig(true);});
["mouseup","mouseleave","touchend"].forEach(n=>origBtn.addEventListener(n,()=>showOrig(false)));
$("#lb-prev").onclick=()=>{if(S.lb.idx>0){S.lb.idx--;showLB();}};
$("#lb-next").onclick=()=>{if(S.lb.idx<S.lb.list.length-1){S.lb.idx++;showLB();}};
function lbToggleInclude(){const e=curLB();if(!e)return;setInclude(e,!inVideo(e));markDirty();syncLB();}
$("#lb-inc").onclick=ev=>{ev.stopPropagation();lbToggleInclude();};
$("#lb-incside").onclick=()=>lbToggleInclude();
// scorrimento col dito (tablet/telefono) per passare alla foto precedente/successiva
(()=>{let sx=null,sy=0;const v=$("#lb-view");
  v.addEventListener("touchstart",ev=>{if(S.crop||ev.touches.length!==1||ev.target.tagName==="VIDEO"||ev.target.tagName==="BUTTON"){sx=null;return;}sx=ev.touches[0].clientX;sy=ev.touches[0].clientY;},{passive:true});
  v.addEventListener("touchend",ev=>{if(sx===null||S.crop)return;const t=ev.changedTouches[0];const dx=t.clientX-sx,dy=t.clientY-sy;sx=null;
    if(Math.abs(dx)>70&&Math.abs(dy)<Math.abs(dx)*0.6){(dx<0?$("#lb-next"):$("#lb-prev")).click();}},{passive:true});})();

// ---------- ritaglio (crop) non distruttivo ----------
const clamp=(v,a,b)=>Math.min(Math.max(v,a),b);
function cropK(){const img=$("#lb-img");const ar=S.crop&&S.crop.ar;if(!img||!ar||!img.naturalWidth)return 0;return img.naturalWidth/(img.naturalHeight*ar);} // h = w*k (coordinate normalizzate)
function cropMaxCentered(k,cx=0.5,cy=0.5){let w=1,h=k;if(h>1){h=1;w=1/k;}
  return [clamp(cx-w/2,0,1-w),clamp(cy-h/2,0,1-h),w,h];}
function startCrop(){
  const e=curLB(),img=$("#lb-img");if(!e||e.kind!=="photo"||!img)return;
  S.crop={r:hasCrop(e)?e.crop_rect.slice():[0,0,1,1],ar:0};
  $("#e-tools").style.display="none";$("#crop-bar").style.display="flex";
  document.querySelectorAll("#crop-ar button").forEach(b=>b.classList.toggle("on",b.dataset.ar==="0"));
  $("#lb-prev").style.display=$("#lb-next").style.display="none";
  const layer=document.createElement("div");layer.id="crop-layer";
  layer.innerHTML='<div id="crop-shade"><div id="crop-box"></div></div><div id="crop-frame">'+["nw","n","ne","e","se","s","sw","w"].map(d=>`<div class="h" data-d="${d}"></div>`).join("")+"</div>";
  $("#lb-view").appendChild(layer);
  img.addEventListener("load",layoutCrop);
  $("#lb-spin").style.display="block";img.src=thumbUrl(e,1600)+"&nocrop=1";
  if(img.complete)layoutCrop();
  layer.addEventListener("pointerdown",cropPointerDown);
}
function endCrop(apply){
  if(!S.crop)return;const e=curLB(),c=S.crop;S.crop=null;
  const layer=$("#crop-layer");if(layer)layer.remove();const img=$("#lb-img");if(img)img.removeEventListener("load",layoutCrop);
  $("#crop-bar").style.display="none";$("#e-tools").style.display="block";$("#lb-prev").style.display=$("#lb-next").style.display="";
  if(!e||e.kind!=="photo")return;
  if(apply!==false){
    const r=apply==="clear"?null:c.r;const full=!r||(r[0]<=0.001&&r[1]<=0.001&&r[2]>=0.998&&r[3]>=0.998);
    e.crop_rect=full?null:r.map(v=>Math.round(v*1e5)/1e5);addEdit(e,"crop_rect");markDirty();
    toast(full?T("Ritaglio rimosso."):T("Ritaglio applicato (anche nel video)."));
  }
  syncLB();lbPreviewSoon();
}
function layoutCrop(){
  const img=$("#lb-img"),layer=$("#crop-layer");if(!img||!layer||!S.crop)return;
  layer.style.left=img.offsetLeft+"px";layer.style.top=img.offsetTop+"px";layer.style.width=img.offsetWidth+"px";layer.style.height=img.offsetHeight+"px";
  drawCrop();
}
function drawCrop(){
  const b=$("#crop-frame");if(!b||!S.crop)return;const [x,y,w,h]=S.crop.r;
  const st={left:x*100+"%",top:y*100+"%",width:w*100+"%",height:h*100+"%"};Object.assign(b.style,st);Object.assign($("#crop-box").style,st);
  const pos={nw:[0,0],n:[50,0],ne:[100,0],e:[100,50],se:[100,100],s:[50,100],sw:[0,100],w:[0,50]};
  b.querySelectorAll(".h").forEach(hd=>{const [l,t]=pos[hd.dataset.d];hd.style.left=l+"%";hd.style.top=t+"%";
    hd.style.display=S.crop.ar&&hd.dataset.d.length===1?"none":"";});
}
function cropLock(r,m,r0){
  const k=cropK();if(!k)return r;let [x,y,w,h]=r;
  const ax=m.includes("w")?r0[0]+r0[2]:m.includes("e")?r0[0]:r0[0]+r0[2]/2;
  const ay=m.includes("n")?r0[1]+r0[3]:m.includes("s")?r0[1]:r0[1]+r0[3]/2;
  if(m==="n"||m==="s")w=h/k;else if(m==="e"||m==="w")h=w*k;else if(h>w*k)w=h/k;else h=w*k;
  const maxW=m.includes("w")?ax:m.includes("e")?1-ax:2*Math.min(ax,1-ax);
  const maxH=m.includes("n")?ay:m.includes("s")?1-ay:2*Math.min(ay,1-ay);
  if(w>maxW){w=maxW;h=w*k;}if(h>maxH){h=maxH;w=h/k;}
  x=m.includes("w")?ax-w:m.includes("e")?ax:ax-w/2;y=m.includes("n")?ay-h:m.includes("s")?ay:ay-h/2;
  return [x,y,w,h];
}
function cropPointerDown(ev){
  if(!S.crop)return;const t=ev.target;const mode=t.classList.contains("h")?t.dataset.d:t.id==="crop-frame"?"move":null;if(!mode)return;
  ev.preventDefault();const layer=$("#crop-layer");const W=layer.offsetWidth,H=layer.offsetHeight;
  const st={mode,r0:S.crop.r.slice(),x:ev.clientX,y:ev.clientY};
  try{layer.setPointerCapture(ev.pointerId);}catch(_){}
  const move=e2=>{const dx=(e2.clientX-st.x)/W,dy=(e2.clientY-st.y)/H;let [x,y,w,h]=st.r0;const m=st.mode;
    if(m==="move"){S.crop.r=[clamp(x+dx,0,1-w),clamp(y+dy,0,1-h),w,h];drawCrop();return;}
    let x1=x+w,y1=y+h;const MIN=0.05;
    if(m.includes("w"))x=clamp(x+dx,0,x1-MIN);if(m.includes("e"))x1=clamp(x1+dx,x+MIN,1);
    if(m.includes("n"))y=clamp(y+dy,0,y1-MIN);if(m.includes("s"))y1=clamp(y1+dy,y+MIN,1);
    let r=[x,y,x1-x,y1-y];if(S.crop.ar)r=cropLock(r,m,st.r0);S.crop.r=r;drawCrop();};
  const up=()=>{layer.removeEventListener("pointermove",move);layer.removeEventListener("pointerup",up);layer.removeEventListener("pointercancel",up);};
  layer.addEventListener("pointermove",move);layer.addEventListener("pointerup",up);layer.addEventListener("pointercancel",up);
}
$("#e-crop").onclick=startCrop;
$("#crop-ok").onclick=()=>endCrop(true);
$("#crop-cancel").onclick=()=>endCrop(false);
$("#crop-clear").onclick=()=>endCrop("clear");
document.querySelectorAll("#crop-ar button").forEach(b=>b.onclick=()=>{if(!S.crop)return;
  document.querySelectorAll("#crop-ar button").forEach(x=>x.classList.toggle("on",x===b));S.crop.ar=+b.dataset.ar||0;
  const k=cropK();if(k){const r=S.crop.r;S.crop.r=cropMaxCentered(k,r[0]+r[2]/2,r[1]+r[3]/2);}drawCrop();});
window.addEventListener("resize",()=>{if(S.crop)layoutCrop();});

document.addEventListener("keydown",ev=>{
  if(!$("#lightbox").classList.contains("show")){if(ev.key==="Escape")document.querySelectorAll(".modal.show").forEach(m=>m.classList.remove("show"));return;}
  if($("#m-time").classList.contains("show")){if(ev.key==="Escape")closeModal("m-time");return;}  // aperta sopra la foto
  if(ev.target.tagName==="INPUT"&&["text","datetime-local","number"].includes(ev.target.type))return;
  if(ev.target.tagName==="SELECT"||ev.target.tagName==="SUMMARY")return;
  if(S.crop){if(ev.key==="Escape"){ev.preventDefault();endCrop(false);}else if(ev.key==="Enter"){ev.preventDefault();endCrop(true);}return;}
  if(ev.key==="ArrowLeft"){ev.preventDefault();$("#lb-prev").click();}
  else if(ev.key==="ArrowRight"){ev.preventDefault();$("#lb-next").click();}
  else if(ev.key===" "){ev.preventDefault();lbToggleInclude();}
  else if(ev.key==="Escape"){closeLB();}
});

// ---------- data e ora (correzioni non distruttive) ----------
const UNKNOWN_DEV="Dispositivo sconosciuto";
const devKey=e=>(e.device||"").trim()||UNKNOWN_DEV;
const isoNorm=v=>{v=String(v||"").trim();if(!v)return null;if(v.length===16)v+=":00";return v.slice(0,19);};
const isoDate=iso=>new Date(isoNorm(iso)+"Z");
const isoAdd=(iso,sec)=>{const d=isoDate(iso);return isNaN(d)?null:new Date(d.getTime()+Math.round(sec)*1000).toISOString().slice(0,19);};
const isoDiff=(a,b)=>(isoDate(a)-isoDate(b))/1000;
function parseOffset(v){
  if(v===null||v===undefined||v==="")return 0;if(typeof v==="number")return v;
  let s=String(v).trim().replace(/\s+/g,"").toLowerCase();if(!s)return 0;const sign=s.startsWith("-")?-1:1;s=s.replace(/^[+-]/,"");
  if(s.includes(":")){const p=s.split(":").map(x=>+x||0);while(p.length<3)p.push(0);return sign*(p[0]*3600+p[1]*60+p[2]);}
  const m=s.match(/^(?:(\d+(?:\.\d+)?)d)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?:in)?)?(?:(\d+(?:\.\d+)?)s)?$/);
  if(m&&(m[1]||m[2]||m[3]||m[4]))return sign*((+m[1]||0)*86400+(+m[2]||0)*3600+(+m[3]||0)*60+(+m[4]||0));
  const n=+s;if(isNaN(n))throw new Error(T("Correzione non valida: ")+v);return sign*n;
}
function fmtOffset(sec){sec=Math.round(+sec||0);if(!sec)return"";const sg=sec<0?"-":"+";let a=Math.abs(sec);const d=Math.floor(a/86400);a%=86400;const h=Math.floor(a/3600);a%=3600;const m=Math.floor(a/60),x=a%60;
  return sg+(d?d+"d":"")+(h?h+"h":"")+(m?m+"m":"")+(x?x+"s":"");}
// correzione che vale per un file: l'ultimo periodo (time_ranges) che ne contiene l'orario originale, altrimenti tutta la fotocamera
const inRange=(r,dev,t)=>!!t&&r.device===dev&&(!r.from||t>=fBound(r.from,false).slice(0,19))&&(!r.to||t<=fBound(r.to,true));
function corrOf(e,offs,ranges){
  offs=offs||S.data.time_offsets||{};ranges=ranges||S.data.time_ranges||[];const dev=devKey(e),t=isoNorm(e.timestamp_orig||e.timestamp);
  const num=v=>{try{return parseOffset(v);}catch(_){return 0;}};
  for(let i=ranges.length-1;i>=0;i--)if(inRange(ranges[i],dev,t))return{sec:num(ranges[i].offset),range:ranges[i]};
  return{sec:num(offs[dev]),range:null};
}
const timeCorrected=e=>e.kind!=="map"&&(!!e.timestamp_manual||!!corrOf(e).sec);
const fmtMin=v=>{const m=/^(\d{4})-(\d\d)-(\d\d)(?:T(\d\d:\d\d))?/.exec(v||"");return m?`${m[3]}/${m[2]}`+(m[4]?" "+m[4]:""):"…";};
const rangeLabel=r=>r.from===r.to&&r.from.length===10?fmtMin(r.from):`${fmtMin(r.from)} – ${r.to.slice(0,10)===r.from.slice(0,10)&&r.to.length>10?r.to.slice(11,16):fmtMin(r.to)}`;
function effTs(e){
  if(e.timestamp_orig===undefined||e.timestamp_orig===null)e.timestamp_orig=e.timestamp||null;
  if(e.timestamp_manual)return isoNorm(e.timestamp_manual);
  const off=corrOf(e).sec;return e.timestamp_orig&&off?isoAdd(e.timestamp_orig,off):e.timestamp_orig;
}
function applyTimes(){
  // ricalcola gli orari effettivi e riordina; le mappe restano prima dell'elemento che le seguiva
  const before=S.data.entries.slice();before.forEach(e=>{if(e.kind!=="map"){const t=effTs(e);if(t)e.timestamp=t;}});
  const media=before.filter(e=>e.kind!=="map");const mb=new Map();let pend=[];
  before.forEach(e=>{if(e.kind==="map")pend.push(e);else if(pend.length){mb.set(e,pend);pend=[];}});
  media.sort((a,b)=>{const x=a.timestamp||"9999",y=b.timestamp||"9999";return x<y?-1:x>y?1:(a.path<b.path?-1:a.path>b.path?1:0);});
  const out=[];media.forEach(e=>{(mb.get(e)||[]).forEach(m=>out.push(m));out.push(e);});out.push(...pend);
  const changed=out.some((e,i)=>e!==before[i]);S.data.entries=out;return changed;
}
function mediaTimeline(){return S.data.entries.filter(e=>e.kind!=="map");}
function afterTimeChange(e,msg){
  const moved=applyTimes();markDirty();
  if(e&&$("#lightbox").classList.contains("show")){S.lb.list=visible();S.lb.idx=S.lb.list.indexOf(e);if(S.lb.idx<0){S.lb.list=[e];S.lb.idx=0;}syncLB();}else render();
  const hasMaps=S.data.entries.some(x=>x.kind==="map");
  toast(msg+(moved?T(" Timeline riordinata."):"")+(moved&&hasMaps?T(" Le mappe tra le tappe si aggiornano solo con ✨ Nuova timeline."):""),moved&&hasMaps?6000:3500);
}
function syncTime(e){
  if(e.kind==="map")return;effTs(e);
  const tl=mediaTimeline();const i=tl.indexOf(e);
  $("#t-dt").value=(e.timestamp||"").slice(0,19);
  $("#t-pos").textContent=i>=0?T`posizione ${i+1} di ${tl.length}`:"";
  $("#t-prev").disabled=i<=0;$("#t-next").disabled=i<0||i>=tl.length-1;
  const {sec:off,range}=corrOf(e),dev=devKey(e);
  $("#t-reset").style.display=e.timestamp_manual?"":"none";
  const dr=$("#t-devreset");dr.style.display=off||range?"":"none";
  dr.textContent=range?T`↩ Annulla correzione del periodo ${rangeLabel(range)} (${fmtOffset(off)||"0"})`:T`↩ Annulla correzione fotocamera (${fmtOffset(off)})`;
  const n=[];if(e.timestamp_orig&&e.timestamp_orig!==e.timestamp)n.push(T("Originale: ")+e.timestamp_orig.replace("T"," "));
  if(e.timestamp_manual)n.push(T("orario impostato a mano"));else if(range)n.push(T`correzione del periodo ${rangeLabel(range)}: ${fmtOffset(off)||"0"}`);else if(off)n.push(T`correzione fotocamera ${fmtOffset(off)}`);
  n.push("📷 "+TD(dev));$("#t-note").textContent=n.join(" • ");
}
$("#t-one").onclick=()=>{const e=curLB();if(!e)return;const v=isoNorm($("#t-dt").value);if(!v||isNaN(isoDate(v))){toast(T("Data/ora non valida"));return;}
  effTs(e);e.timestamp_manual=v;afterTimeChange(e,T("Orario aggiornato per questo file."));};
$("#t-dev").onclick=()=>{const e=curLB();if(!e)return;const v=isoNorm($("#t-dt").value);if(!v||isNaN(isoDate(v))){toast(T("Data/ora non valida"));return;}
  effTs(e);if(!e.timestamp_orig){toast(T("Questo file non ha un orario originale: usa «Solo questo file»"));return;}
  if(corrOf(e).range){toast(T("Questa foto è in un periodo già corretto: cambialo con «Questa fotocamera, in un periodo…»"),5000);return;}
  const dev=devKey(e),off=Math.round(isoDiff(v,e.timestamp_orig));S.data.time_offsets=S.data.time_offsets||{};
  if(off)S.data.time_offsets[dev]=off;else delete S.data.time_offsets[dev];e.timestamp_manual=null;
  const cnt=mediaTimeline().filter(x=>devKey(x)===dev).length;
  afterTimeChange(e,off?T`Spostati di ${fmtOffset(off)} i ${cnt} file di «${TD(dev)}».`:T`Nessuna correzione per «${TD(dev)}».`);};
$("#t-reset").onclick=()=>{const e=curLB();if(!e)return;e.timestamp_manual=null;afterTimeChange(e,T("Ripristinato l'orario automatico del file."));};
$("#t-devreset").onclick=()=>{const e=curLB();if(!e)return;const dev=devKey(e),{range}=corrOf(e);
  if(range){S.data.time_ranges=S.data.time_ranges.filter(r=>r!==range);afterTimeChange(e,T`Annullata la correzione di «${TD(dev)}» nel periodo ${rangeLabel(range)}.`);return;}
  if(S.data.time_offsets)delete S.data.time_offsets[dev];afterTimeChange(e,T`Annullata la correzione di «${TD(dev)}».`);};
function moveBy(dir){
  const e=curLB();if(!e)return;applyTimes();const tl=mediaTimeline();const i=tl.indexOf(e);const j=i+dir;if(i<0||j<0||j>=tl.length)return;
  const nb=tl[j],far=tl[j+dir];let t;
  if(far&&far.timestamp&&nb.timestamp){const gap=isoDiff(nb.timestamp,far.timestamp);t=Math.abs(gap)>=2?isoAdd(far.timestamp,gap/2):isoAdd(nb.timestamp,dir);}
  else t=nb.timestamp?isoAdd(nb.timestamp,dir):null;
  if(!t){toast(T("Il file vicino non ha un orario: impostalo a mano"));return;}
  e.timestamp_manual=t;afterTimeChange(e,dir<0?T("Spostato prima."):T("Spostato dopo."));
}
$("#t-prev").onclick=()=>moveBy(-1);$("#t-next").onclick=()=>moveBy(1);
// Finestra 🕒 Orari fotocamere: si lavora su una bozza (TM.rows), il progetto cambia solo con «Applica».
// Riga: {dev, mode: "all" | "day" | "range", from, to, val}; from/to sono orari originali della fotocamera.
const TM={rows:[],files:new Map(),pick:null,clear:null,all:false};
const dayT=iso=>iso?`${iso.slice(8,10)}/${iso.slice(5,7)} ${iso.slice(11,19)}`:"–";
const smallThumb=e=>`<img loading="lazy" alt="" src="${esc(thumbUrl(e,320))}">`;
const tmDays=dev=>{const m=new Map();(TM.files.get(dev)||[]).forEach(e=>{const d=(e.timestamp_orig||"").slice(0,10);if(d)m.set(d,(m.get(d)||0)+1);});return [...m.entries()].sort();};
const tmRange=r=>({device:r.dev,from:r.from,to:r.mode==="day"?r.from:r.to});
const tmRowFiles=r=>(TM.files.get(r.dev)||[]).filter(e=>r.mode==="all"||((r.from||r.to)&&inRange(tmRange(r),r.dev,isoNorm(e.timestamp_orig))));
function tmDraft(){  // bozza -> valori del progetto; bad = righe da completare
  const offs={},ranges=[],bad=[];
  TM.rows.forEach(r=>{let v=null;r.bad=false;try{v=Math.round(parseOffset(r.val));}catch(_){r.bad=true;}
    if(r.mode==="all"){if(v)offs[r.dev]=v;}
    else{const g=tmRange(r);r.bad=r.bad||!r.val.trim();
      if(!g.from&&!g.to)r.msg=T("Scegli il periodo da correggere");else if(g.from&&g.to&&fBound(g.from,false)>fBound(g.to,true))r.msg=T("Il periodo finisce prima di iniziare");else r.msg="";
      if(!r.bad&&!r.msg)ranges.push({...g,offset:v});}
    if(r.bad||r.msg)bad.push(r);});
  return{offs,ranges,bad};
}
function tmOpen(focus){
  TM.files=new Map();mediaTimeline().forEach(e=>{effTs(e);const k=devKey(e);if(!TM.files.has(k))TM.files.set(k,[]);TM.files.get(k).push(e);});
  const offs=S.data.time_offsets||{},ranges=S.data.time_ranges||[];
  [...Object.keys(offs),...ranges.map(r=>r.device)].forEach(k=>{if(!TM.files.has(k))TM.files.set(k,[]);});
  const show=v=>{try{return fmtOffset(parseOffset(v));}catch(_){return String(v);}};
  TM.rows=[];TM.pick=TM.clear=null;TM.all=false;
  [...TM.files.entries()].sort((a,b)=>b[1].length-a[1].length).forEach(([k,l])=>{
    l.sort((a,b)=>(a.timestamp_orig||"")<(b.timestamp_orig||"")?-1:1);
    TM.rows.push({dev:k,mode:"all",val:show(offs[k])});
    ranges.filter(r=>r.device===k).forEach(r=>TM.rows.push({dev:k,mode:r.from&&r.from===r.to&&r.from.length===10?"day":"range",from:r.from||"",to:r.to||"",val:show(r.offset)||"0",src:r}));});
  if(focus)focus();
  tmRender();openModal("m-time");
  if(TM.focus){const el=document.querySelector(`#t-rows [data-i="${TM.rows.indexOf(TM.focus)}"]`);if(el)el.scrollIntoView({block:"center"});TM.focus=null;}
}
function tmAdd(dev,day){
  const days=tmDays(dev);const r={dev,mode:"day",from:day||(days[0]||[""])[0],to:"",val:""};
  let at=TM.rows.length;for(let i=0;i<TM.rows.length;i++)if(TM.rows[i].dev===dev)at=i+1;TM.rows.splice(at,0,r);return r;
}
function tmRender(){
  $("#t-rows").innerHTML=TM.rows.map((r,i)=>{
    const inp=`<div class="c"><input type="text" data-k="val" value="${esc(r.val)}" placeholder="${T("es. +1h")}" title="${T("Correzione")}"><button data-a="pick" title="${T("Scegli una foto e indica la sua ora giusta: lo scarto lo calcola il programma")}">${T("📷 Da una foto")}</button></div><div class="n"></div>`;
    if(r.mode==="all"){const o=(TM.files.get(r.dev)||[]).map(e=>e.timestamp_orig).filter(Boolean);
      return `<div class="tr" data-i="${i}"><div class="p"><b>${esc(TD(r.dev))}</b><span class="mute">${T("tutto il viaggio")} • ${esc(fmtMin(o[0]))} → ${esc(fmtMin(o[o.length-1]))}</span></div>${inp}<button data-a="add" title="${T("Aggiungi una correzione valida solo in un periodo")}">${T("＋ Periodo")}</button></div>`;}
    const days=tmDays(r.dev);if(r.mode==="day"&&r.from&&!days.some(d=>d[0]===r.from))days.push([r.from,0]);
    const when=r.mode==="day"?`<select data-k="from">${days.map(([d,c])=>`<option value="${d}" ${d===r.from?"selected":""}>${esc(dayLabel(d))} (${c})</option>`).join("")}</select>`
      :`<input type="datetime-local" data-k="from" value="${esc(fBound(r.from,false).slice(0,16))}"> → <input type="datetime-local" data-k="to" value="${esc(fBound(r.to,true).slice(0,16))}">`;
    return `<div class="tr per" data-i="${i}"><div class="p"><select data-k="mode"><option value="day" ${r.mode==="day"?"selected":""}>${T("un giorno")}</option><option value="range" ${r.mode==="range"?"selected":""}>${T("da… a…")}</option></select>${when}</div>${inp}<button data-a="del" title="${T("Togli questo periodo")}">✕</button></div>`;}).join("");
  tmPick();tmUpdate();
}
$("#t-rows").addEventListener("input",ev=>{const el=ev.target,k=el.dataset.k;if(k!=="val")return;TM.rows[+el.closest(".tr").dataset.i].val=el.value;tmUpdate();});
$("#t-rows").addEventListener("change",ev=>{
  const el=ev.target,k=el.dataset.k;if(!k)return;const r=TM.rows[+el.closest(".tr").dataset.i];
  if(k==="val"){try{const v=parseOffset(el.value);r.val=el.value=fmtOffset(v)||(r.mode!=="all"&&el.value.trim()?"0":"");}catch(_){}tmUpdate();return;}
  if(k==="mode"){
    if(el.value==="range"){const l=tmRowFiles(r).map(e=>e.timestamp_orig),d=r.from.slice(0,10);r.from=l.length?l[0].slice(0,16):d&&d+"T00:00";r.to=l.length?l[l.length-1].slice(0,16):d&&d+"T23:59";}
    else{r.from=(r.from||r.to).slice(0,10)||(tmDays(r.dev)[0]||[""])[0];r.to="";}
    r.mode=el.value;tmRender();return;}
  r[k]=el.value;if(TM.pick&&TM.pick.row===r)tmPick();tmUpdate();
});
$("#t-rows").addEventListener("click",ev=>{
  const b=ev.target.closest("button[data-a]");if(!b)return;const r=TM.rows[+b.closest(".tr").dataset.i];
  if(b.dataset.a==="add")tmAdd(r.dev);
  else if(b.dataset.a==="del"){TM.rows=TM.rows.filter(x=>x!==r);if(TM.pick&&TM.pick.row===r)TM.pick=null;}
  else TM.pick=TM.pick&&TM.pick.row===r?null:{row:r,e:null};
  tmRender();
});
// --- scarto calcolato da una foto di cui si conosce l'ora giusta
function tmPick(){
  const box=$("#t-pick"),p=TM.pick;box.style.display=p?"":"none";if(!p){box.innerHTML="";return;}
  const l=tmRowFiles(p.row).filter(e=>e.timestamp_orig);if(!l.includes(p.e))p.e=null;
  box.innerHTML=`<div>${T`Scegli una foto di «${esc(TD(p.row.dev))}» di cui conosci l'ora giusta (per esempio con un orologio, o scattata insieme a un'altra):`}</div>
    <div id="t-strip">${l.map((e,i)=>`<button data-i="${i}" class="${e===p.e?"on":""}" title="${esc(e.rel_path||e.path)}">${smallThumb(e)}${esc(dayT(e.timestamp_orig))}</button>`).join("")||`<span class="mute">${T("Nessun file con un orario in questo periodo")}</span>`}</div><div id="t-pform"></div>`;
  $("#t-strip").onclick=ev=>{const b=ev.target.closest("button");if(!b)return;p.e=l[+b.dataset.i];$("#t-strip").querySelectorAll("button").forEach(x=>x.classList.toggle("on",x===b));tmPickForm();};
  const on=$("#t-strip .on");if(on)on.scrollIntoView({block:"nearest",inline:"center"});
  tmPickForm();
}
function tmPickForm(){
  const p=TM.pick,e=p.e,f=$("#t-pform");if(!e){f.innerHTML="";return;}
  let off=0;try{off=parseOffset(p.row.val);}catch(_){}
  const right=isoNorm(e.timestamp_manual)||isoAdd(e.timestamp_orig,off);
  f.innerHTML=`<div class="row"><img id="t-big" alt="" src="${esc(thumbUrl(e,640))}"><div><div class="mute">${T("Originale: ")}${esc(dayT(e.timestamp_orig))}</div>
    <div class="row"><label>${T("Ora giusta")} <input type="datetime-local" step="1" id="t-right" value="${esc(right)}"></label></div><button class="pri" id="t-use"></button></div></div>`;
  const get=()=>{const v=isoNorm($("#t-right").value);return v&&!isNaN(isoDate(v))?Math.round(isoDiff(v,e.timestamp_orig)):null;};
  const lab=()=>{const v=get();$("#t-use").disabled=v===null;$("#t-use").textContent=T`Usa questo scarto (${v===null?"?":fmtOffset(v)||"0"})`;};
  $("#t-right").oninput=lab;lab();
  $("#t-use").onclick=()=>{const v=get();if(v===null)return;p.row.val=fmtOffset(v)||(p.row.mode==="all"?"":"0");TM.pick=null;tmRender();};
}
// --- anteprima: conteggi, avvisi e timeline prima/dopo accanto agli scatti delle altre fotocamere
function tmUpdate(){
  const {offs,ranges,bad}=tmDraft();
  document.querySelectorAll("#t-rows .tr").forEach(el=>{const r=TM.rows[+el.dataset.i],n=tmRowFiles(r).length;
    el.querySelector("[data-k=val]").classList.toggle("err",r.bad&&!!r.val.trim());el.querySelector(".n").textContent=n===1?T("1 file"):T`${n} file`;});
  const media=mediaTimeline(),after=new Map();let changed=0,manual=0;
  media.forEach(e=>{const c=corrOf(e,offs,ranges);
    if(e.timestamp_manual&&!(e===TM.clear&&c.range)){if(c.sec)manual++;after.set(e,e.timestamp||"");return;}
    const t=e.timestamp_orig?(c.sec?isoAdd(e.timestamp_orig,c.sec):e.timestamp_orig):"";after.set(e,t);if(t!==(e.timestamp||""))changed++;});
  const warn=bad.filter(r=>r.msg).map(r=>`${TD(r.dev)}: ${r.msg}`);
  for(let i=0;i<ranges.length;i++)for(let j=i+1;j<ranges.length;j++){const a=ranges[i],b=ranges[j];
    if(a.device!==b.device||fBound(a.from,false)>(fBound(b.to,true)||"9")||fBound(b.from,false)>(fBound(a.to,true)||"9"))continue;
    const n=(TM.files.get(a.device)||[]).filter(e=>{const t=isoNorm(e.timestamp_orig);return inRange(a,a.device,t)&&inRange(b,b.device,t);}).length;
    warn.push(T`«${TD(a.device)}»: i periodi ${rangeLabel(a)} e ${rangeLabel(b)} si sovrappongono. Per i ${n} file in comune vale il secondo.`);}
  $("#t-sum").innerHTML=warn.map(w=>`<div class="twarn">⚠ ${esc(w)}</div>`).join("")+
    `<span class="badge ${changed?"ok":""}">${changed?(changed===1?T("1 file cambia orario"):T`${changed} file cambiano orario`):T("Nessun orario cambia rispetto a ora")}</span>`+
    (manual?` <span class="mute">${T`${manual} con l'orario impostato a mano restano come sono`}</span>`:"");
  const tl=media.slice().sort((a,b)=>{const x=after.get(a)||"9999",y=after.get(b)||"9999";return x<y?-1:x>y?1:a.path<b.path?-1:a.path>b.path?1:0;});
  const is=e=>after.get(e)!==(e.timestamp||""),keep=new Set();
  tl.forEach((e,i)=>{if(is(e))for(let k=i-1;k<=i+1;k++)if(tl[k])keep.add(k);});
  let idx=[...keep].sort((a,b)=>a-b);const tot=idx.length,LIM=40;if(!TM.all)idx=idx.slice(0,LIM);let last=null;
  $("#t-prevw").innerHTML=idx.map(i=>{const e=tl[i],c=is(e),gap=last!==null&&i>last+1?'<div class="tp gap">⋯</div>':"";last=i;
    return gap+`<div class="tp ${c?"ch":""}">${smallThumb(e)}<div>${c?`${esc(dayT(e.timestamp))} → <b>${esc(dayT(after.get(e)))}</b>`:esc(dayT(e.timestamp))}</div><div title="${esc(e.rel_path||e.path)}">📷 ${esc(TD(devKey(e)))}</div></div>`;}).join("")+
    (idx.length<tot?`<div class="tp gap"><button id="t-more">${T`Mostra gli altri ${tot-idx.length}`}</button></div>`:"");
  const more=$("#t-more");if(more)more.onclick=()=>{TM.all=true;tmUpdate();};
}
$("#btn-times").onclick=()=>{if(S.data)tmOpen();};
$("#t-per").onclick=()=>{
  const e=curLB();if(!e)return;const v=isoNorm($("#t-dt").value);if(!v||isNaN(isoDate(v))){toast(T("Data/ora non valida"));return;}
  effTs(e);if(!e.timestamp_orig){toast(T("Questo file non ha un orario originale: usa «Solo questo file»"));return;}
  const off=Math.round(isoDiff(v,e.timestamp_orig)),src=corrOf(e).range,touched=v!==isoNorm(e.timestamp)||!!e.timestamp_manual;
  tmOpen(()=>{
    let r=src&&TM.rows.find(x=>x.src===src);if(!r)r=tmAdd(devKey(e),e.timestamp_orig.slice(0,10));
    if(touched){r.val=fmtOffset(off)||"0";TM.clear=e;}else TM.pick={row:r,e};  // ora non ancora corretta: la si indica qui
    TM.focus=r;});
};
$("#t-devs-apply").onclick=()=>{
  const {offs,ranges,bad}=tmDraft();
  if(bad.length){const r=bad[0];toast(`${TD(r.dev)}: `+(r.msg||(r.val.trim()?T("Correzione non valida: ")+r.val:T("scrivi di quanto spostare gli orari nel periodo, oppure toglilo con ✕"))),5000);return;}
  S.data.time_offsets=offs;if(ranges.length)S.data.time_ranges=ranges;else delete S.data.time_ranges;
  if(TM.clear&&corrOf(TM.clear).range)TM.clear.timestamp_manual=null;
  closeModal("m-time");const n=Object.keys(offs).length+ranges.length;
  afterTimeChange($("#lightbox").classList.contains("show")?curLB():null,n?(n===1?T("Una correzione d'orario attiva."):T`${n} correzioni d'orario attive.`):T("Nessuna correzione d'orario attiva."));
};

// ---------- filtro media (inclusione / esclusione) ----------
const ROOT_FOLDER="(cartella principale)";
const folderKey=e=>{const r=(e.rel_path||"").replace(/\\/g,"/");const i=r.lastIndexOf("/");return i>0?r.slice(0,i):ROOT_FOLDER;};
function normFilter(f){f=f||{};const a=k=>(f[k]||[]).map(String).filter(x=>x.trim());
  return {enabled:f.enabled!==false,date_from:(f.date_from||"").trim(),date_to:(f.date_to||"").trim(),exclude_days:a("exclude_days"),
    exclude_ranges:(f.exclude_ranges||[]).map(r=>Array.isArray(r)?{from:r[0]||"",to:r[1]||""}:{from:r.from||"",to:r.to||""}).filter(r=>r.from||r.to),
    exclude_devices:a("exclude_devices"),exclude_kinds:a("exclude_kinds"),exclude_folders:a("exclude_folders"),exclude_undated:!!f.exclude_undated};}
function filterActive(f){f=normFilter(f);return f.enabled&&!!(f.date_from||f.date_to||f.exclude_days.length||f.exclude_ranges.length||f.exclude_devices.length||f.exclude_kinds.length||f.exclude_folders.length||f.exclude_undated);}
function fBound(v,end){v=(v||"").trim().replace(" ","T");if(!v)return"";if(/^\d{4}-\d{2}-\d{2}$/.test(v))return v+(end?"T23:59:59.999":"T00:00:00");if(v.length===16)return v+(end?":59.999":":00");return v;}
const fmtB=b=>{const m=/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)/.exec(b);return m?`${m[3]}/${m[2]}/${m[1]} ${m[4]}:${m[5]}`:b;};
function filterReason(e,f){
  if(e.kind==="map"||e.filter_override)return"";f=f||S._flt;if(!f||!f.enabled)return"";
  if(f.exclude_kinds.includes(e.kind))return e.kind==="video"?"tipo video":"tipo foto";
  if(f.exclude_devices.length&&f.exclude_devices.includes(devKey(e)))return"fotocamera "+devKey(e);
  if(f.exclude_folders.length&&f.exclude_folders.includes(folderKey(e)))return"cartella "+folderKey(e);
  const t=e.timestamp?e.timestamp.slice(0,19):"";if(!t)return f.exclude_undated?"senza data":"";
  const lo=fBound(f.date_from,false),hi=fBound(f.date_to,true);
  if(lo&&t<lo.slice(0,19))return"prima del "+fmtB(lo);if(hi&&t>hi)return"dopo il "+fmtB(hi);
  if(f.exclude_days.includes(t.slice(0,10)))return"giorno "+t.slice(8,10)+"/"+t.slice(5,7)+"/"+t.slice(0,4);
  for(const r of f.exclude_ranges){const a=fBound(r.from,false),b=fBound(r.to,true);if((!a||t>=a.slice(0,19))&&(!b||t<=b))return`fascia esclusa ${a?fmtB(a).slice(0,11):"…"}${a?fmtB(a).slice(11):""}–${b?fmtB(b).slice(11):"…"}`;}
  return"";
}
// mappe automatiche senza media nel filtro prima o dopo: il render le salta (drop_orphan_auto_maps)
function orphanMaps(){
  const out=new Set();let seen=false,wait=null;
  S.data.entries.forEach(e=>{
    if(e.kind==="map"){wait=null;if(!e.map_manual){out.add(e);if(seen)wait=e;}}
    else if(!filterReason(e)){seen=true;if(wait){out.delete(wait);wait=null;}}
  });return out;
}
const filterOrphan=e=>!!S._orph&&S._orph.has(e);
const inVideo=e=>e.include&&!filterReason(e)&&!filterOrphan(e);
function syncFilterCache(){S._flt=S.data&&filterActive(S.data.media_filter)?normFilter(S.data.media_filter):null;S._orph=S._flt?orphanMaps():null;}
function updFilterBtn(){syncFilterCache();const b=$("#btn-filter");if(!b)return;const n=S._flt?S.data.entries.filter(e=>filterReason(e)).length:0;
  b.classList.toggle("on",!!S._flt);b.textContent=S._flt?T`⛔ Filtro media (${n} fuori)`:T("⛔ Filtro media");}
const FL={f:null};
const dayLabel=d=>{const x=new Date(d+"T12:00:00");return isNaN(x)?d:x.toLocaleDateString(LOCALE,{weekday:"short",day:"2-digit",month:"2-digit"});};
function flRead(){
  const f=FL.f;f.enabled=$("#fl-on").checked;f.exclude_undated=$("#fl-undated").checked;
  const dt=(d,t)=>d?(t?d+"T"+t:d):"";f.date_from=dt($("#fl-from-d").value,$("#fl-from-t").value);f.date_to=dt($("#fl-to-d").value,$("#fl-to-t").value);
  f.exclude_ranges=[...document.querySelectorAll("#fl-ranges .frow")].map(r=>({from:r.querySelector(".rf").value,to:r.querySelector(".rt").value})).filter(r=>r.from||r.to);
}
function flChips(id,items,list,cls){ // items: [key,label,count,faded]
  $(id).innerHTML=items.map(([k,l,c,fd])=>`<button data-k="${esc(k)}" class="${list.includes(k)?"off":""} ${fd?"out":""}" title="${list.includes(k)?T("Escluso: clic per rimetterlo"):T("Clic per escludere")}">${esc(l)}<span class="cnt">${c}</span></button>`).join("")||`<span class="mute">—</span>`;
  document.querySelectorAll(id+" button").forEach(b=>b.onclick=()=>{const k=b.dataset.k;const i=list.indexOf(k);if(i>=0)list.splice(i,1);else list.push(k);flRender();});
}
function flRender(){
  flRead();const f=FL.f,nf=normFilter(f);const media=mediaTimeline();
  const lo=fBound(f.date_from,false),hi=fBound(f.date_to,true);
  const days=new Map();media.forEach(e=>{const d=(e.timestamp||"").slice(0,10);if(d)days.set(d,(days.get(d)||0)+1);});
  flChips("#fl-days",[...days.entries()].sort().map(([d,c])=>[d,dayLabel(d),c,(lo&&d+"T23:59:59.999"<lo)||(hi&&d+"T00:00:00">hi)]),f.exclude_days);
  const cnt=(fn)=>{const m=new Map();media.forEach(e=>{const k=fn(e);m.set(k,(m.get(k)||0)+1);});return [...m.entries()].sort((a,b)=>b[1]-a[1]);};
  flChips("#fl-devs",cnt(devKey).map(([k,c])=>[k,TD(k),c]),f.exclude_devices);
  flChips("#fl-kinds",[["photo",T("📷 Foto"),media.filter(e=>e.kind==="photo").length],["video","🎬 Video",media.filter(e=>e.kind==="video").length]],f.exclude_kinds);
  const folders=cnt(folderKey);$("#fl-folders-box").style.display=folders.length>1||f.exclude_folders.length?"":"none";
  flChips("#fl-folders",folders.map(([k,c])=>[k,k===ROOT_FOLDER?TD(k):k,c]),f.exclude_folders);
  const out=media.filter(e=>filterReason(e,nf)),keep=media.filter(e=>!filterReason(e,nf));
  const inc=keep.filter(e=>e.include);
  $("#fl-sum").textContent=nf.enabled?T`Nel filtro ${keep.length} di ${media.length} media (${inc.filter(e=>e.kind==="photo").length} foto e ${inc.filter(e=>e.kind==="video").length} video nel video) • fuori filtro ${out.length}`:T("Filtro disattivato: tutti i media seguono solo le tue scelte");
}
function flRangeRow(r){const d=document.createElement("div");d.className="frow";
  d.innerHTML=`${T("dal")} <input type="datetime-local" class="rf" value="${esc((r.from||"").slice(0,16))}"> ${T("al")} <input type="datetime-local" class="rt" value="${esc((r.to||"").slice(0,16))}"> <button title="${T("Togli questa fascia")}">✕</button>`;
  d.querySelector("button").onclick=()=>{d.remove();flRender();};d.querySelectorAll("input").forEach(i=>i.onchange=flRender);$("#fl-ranges").appendChild(d);}
$("#btn-filter").onclick=()=>{
  if(!S.data)return;FL.f=normFilter(S.data.media_filter||{});const f=FL.f;
  const split=v=>{v=(v||"").replace(" ","T");return [v.slice(0,10),v.length>10?v.slice(11,16):""];};
  const [fd,ft]=split(f.date_from),[td,tt]=split(f.date_to);
  $("#fl-from-d").value=fd;$("#fl-from-t").value=ft;$("#fl-to-d").value=td;$("#fl-to-t").value=tt;
  $("#fl-on").checked=!S.data.media_filter||f.enabled;$("#fl-undated").checked=f.exclude_undated;
  $("#fl-ranges").innerHTML="";f.exclude_ranges.forEach(flRangeRow);
  const ts=mediaTimeline().map(e=>e.timestamp).filter(Boolean).sort();
  ["#fl-from-d","#fl-to-d"].forEach(id=>{$(id).min=ts.length?ts[0].slice(0,10):"";$(id).max=ts.length?ts[ts.length-1].slice(0,10):"";});
  flRender();openModal("m-filter");
};
["#fl-on","#fl-undated","#fl-from-d","#fl-from-t","#fl-to-d","#fl-to-t"].forEach(id=>$(id).addEventListener("change",flRender));
$("#fl-per-clear").onclick=()=>{["#fl-from-d","#fl-from-t","#fl-to-d","#fl-to-t"].forEach(id=>$(id).value="");flRender();};
$("#fl-addrange").onclick=()=>{const ts=mediaTimeline().map(e=>e.timestamp).filter(Boolean).sort();const d=(ts[0]||"").slice(0,10);flRangeRow({from:d?d+"T12:00":"",to:d?d+"T14:00":""});flRender();};
function flDone(msg){closeModal("m-filter");markDirty();syncFilterCache();
  const n=S.data.entries.filter(e=>filterReason(e)).length;render();
  toast(msg||(S._flt?T`Filtro applicato: ${n} media fuori filtro, ora nascosti (li trovi nella vista «Fuori filtro»). Premi «⏱ Adatta foto MP3» per ricalcolare le durate, oppure ✨ Nuova timeline per ripescare in un nuovo progetto le foto scartate per la musica e rifare le mappe.`:T("Filtro disattivato.")),7000);}
$("#fl-apply").onclick=()=>{flRead();const f=normFilter(FL.f);
  for(const r of f.exclude_ranges)if(r.from&&r.to&&r.from>r.to){toast(T("Una fascia oraria finisce prima di iniziare"),4000);return;}
  if(f.date_from&&f.date_to&&fBound(f.date_from,false)>fBound(f.date_to,true)){toast(T("Il periodo finisce prima di iniziare"),4000);return;}
  if(filterActive({...f,enabled:true}))S.data.media_filter=f;else delete S.data.media_filter;
  if(S.filter==="flt")S.filter="all";flDone();};
$("#fl-clear").onclick=()=>{delete S.data.media_filter;if(S.filter==="flt")S.filter="all";flDone(T("Filtro rimosso: contano solo le tue scelte su ogni file."));};

// ---------- opzioni cartella media (sottocartelle / RAW) ----------
function mediaCountText(c,rec,noraw){
  c=c||{};const media=(c.media_here||0)+(rec?(c.media_sub||0):0);const raw=(c.raw_here||0)+(rec?(c.raw_sub||0):0);
  let t=T`Verranno letti ${media} foto/video`+(c.truncated?T(" (conteggio parziale)"):"");
  if(raw)t+=noraw?T` • ${raw} RAW esclusi`:T` + fino a ${raw} RAW (saltati quelli col JPEG accanto)`;
  if(!rec&&(c.media_sub||c.raw_sub))t+=T` • ${(c.media_sub||0)+(c.raw_sub||0)} file nelle sottocartelle ignorati`;
  return t;
}
function syncMediaOpt(){if(!S.data)return;S.data.options=S.data.options||{};S.data.options.recursive=$("#f-rec").checked;S.data.options.include_raw=!$("#f-noraw").checked;
  markDirty();toast(T("Opzioni media cambiate: usa 📋 Aggiorna lista per rileggere la cartella"));}
$("#f-rec").addEventListener("change",syncMediaOpt);$("#f-noraw").addEventListener("change",syncMediaOpt);
async function countNewMedia(){const d=$("#n-media").value.trim();if(!d){$("#n-mcount").textContent="";return;}
  try{const j=await api("/api/browse?kind=media&path="+encodeURIComponent(d));$("#n-mcount").textContent=mediaCountText(j.counts,$("#n-rec").checked,$("#n-noraw").checked);}catch(e){$("#n-mcount").textContent="";}}
["n-rec","n-noraw"].forEach(id=>$("#"+id).addEventListener("change",countNewMedia));
function browseWill(){if(B.kind==="media")$("#b-will").textContent=mediaCountText(B.counts,$("#b-rec").checked,$("#b-noraw").checked);}
["b-rec","b-noraw"].forEach(id=>$("#"+id).addEventListener("change",browseWill));

// ---------- browser cartelle ----------
let B={kind:"media",target:null,path:""};
async function browse(kind,target){
  B={kind,target,path:""};let cur=target?$("#"+target).value.trim():"";if(!cur&&(kind==="workdir"||kind==="project"))cur=S.info.workdir||"";
  const outDir=kind==="output"&&!cur?S.info.output_dir||"":"";
  $("#b-title").textContent={media:T("📁 Scegli la cartella dei media"),mp3:T("🎵 Scegli la cartella degli MP3"),output:T("🎬 Scegli dove salvare il video"),
    workdir:T("📂 Scegli la cartella dei progetti"),project:T("📄 Apri un progetto .json")}[kind];
  $("#b-mp4wrap").style.display=kind==="output"?"block":"none";
  $("#b-jsonwrap").style.display=(kind==="workdir"||kind==="project")?"block":"none";
  $("#b-mediaopts").style.display=kind==="media"?"flex":"none";
  if(kind==="media"){const pre=target==="f-media"?"f":"n";$("#b-rec").checked=$("#"+pre+"-rec").checked;$("#b-noraw").checked=$("#"+pre+"-noraw").checked;}
  $("#b-choose").style.display=kind==="project"?"none":"";
  $("#b-choose").textContent=kind==="output"?T("Usa questo file"):(kind==="workdir"&&!target?T("Usa questa cartella per i progetti"):T("Scegli questa cartella"));
  let start=cur;if(kind==="output"&&cur){const parts=cur.split(/[\\/]/);$("#b-fname").value=parts.pop()||"vacanze.mp4";start=parts.join("/")||"/";}
  if(kind==="output"&&!cur)$("#b-fname").value=(S.name?S.name.replace(/\.json$/i,""):"vacanze")+".mp4";
  if(outDir)start=outDir;
  $("#b-mkrow").style.display="none";
  openModal("m-browse");await browseTo(start);
}
async function browseTo(p){
  try{const j=await api("/api/browse?kind="+B.kind+"&path="+encodeURIComponent(p||""));B.path=j.path;B.sep=j.sep||"/";$("#b-path").value=j.path;
    $("#b-short").innerHTML=j.shortcuts.map(s=>`<button data-p="${esc(s.path)}">${esc(TD(s.label))}</button>`).join("");
    document.querySelectorAll("#b-short button").forEach(b=>b.onclick=()=>browseTo(b.dataset.p));
    const c=j.counts||{};B.counts=c;
    $("#b-counts").textContent=B.kind==="media"
      ?T`Qui: ${c.media_here||0} foto/video`+(c.raw_here?` + ${c.raw_here} RAW`:"")+T` • nelle ${c.subdirs||0} sottocartelle: ${c.media_sub||0} foto/video`+(c.raw_sub?` + ${c.raw_sub} RAW`:"")+(c.truncated?T(" (conteggio parziale)"):"")
      :T`In questa cartella: ${c.media||0} media • ${c.mp3||0} mp3 • ${c.mp4||0} mp4`+(c.truncated?T(" (conteggio parziale)"):"");
    browseWill();
    $("#b-list").innerHTML=(j.dirs.length?j.dirs.map(d=>`<div data-p="${esc(d.path)}">📁 ${esc(d.name)}</div>`).join(""):`<div class="mute">${T("Nessuna sottocartella")}</div>`)+(j.files||[]).filter(f=>!f.project).map(f=>`<div class="mute">🎵 ${esc(f.name)}</div>`).join("");
    const pj=(j.files||[]).filter(f=>f.project);
    $("#b-json").innerHTML=pj.map(f=>`<div data-f="${esc(f.path)}">🗂 ${esc(f.name)}</div>`).join("")||`<div class="mute">${T("Nessun progetto qui")}</div>`;
    document.querySelectorAll("#b-json div[data-f]").forEach(d=>d.onclick=()=>openProjectFile(d.dataset.f));
    document.querySelectorAll("#b-list div[data-p]").forEach(d=>d.onclick=()=>browseTo(d.dataset.p));
    $("#b-mp4").innerHTML=(j.mp4s||[]).map(f=>`<div data-n="${esc(f.name)}" data-p="${esc(f.path)}">🎬 ${esc(f.name)} <span class="mute">(${f.size_mb} MB)</span> <button data-play="${esc(f.path)}">▶</button></div>`).join("")||`<div class="mute">${T("Nessun MP4")}</div>`;
    document.querySelectorAll("#b-mp4 div[data-n]").forEach(d=>d.onclick=ev=>{if(ev.target.dataset.play){ev.stopPropagation();showVideo(ev.target.dataset.play);return;}$("#b-fname").value=d.dataset.n;});
    $("#b-up").onclick=()=>j.parent&&browseTo(j.parent);
  }catch(e){toast(e.message);}
}
$("#b-go").onclick=()=>browseTo($("#b-path").value);
$("#b-mkbtn").onclick=()=>{$("#b-mkrow").style.display="flex";$("#b-mkname").value="";$("#b-mkname").focus();};
$("#b-mkno").onclick=()=>{$("#b-mkrow").style.display="none";};
async function makeDir(){const name=$("#b-mkname").value.trim();if(!name)return;
  try{const r=await post("/api/mkdir",{parent:B.path,name});$("#b-mkrow").style.display="none";toast(T("Cartella creata: ")+r.path);await browseTo(r.path);}catch(e){toast(e.message,4000);}}
$("#b-mkok").onclick=makeDir;
$("#b-mkname").addEventListener("keydown",e=>{if(e.key==="Enter")makeDir();if(e.key==="Escape")$("#b-mkrow").style.display="none";});
$("#b-path").addEventListener("keydown",e=>{if(e.key==="Enter")browseTo(e.target.value);});
$("#b-choose").onclick=()=>{
  if(B.kind==="workdir"&&!B.target){closeModal("m-browse");setWorkdir(B.path);return;}
  let v=B.path;if(B.kind==="output"){let f=$("#b-fname").value.trim()||"vacanze.mp4";if(!/\.mp4$/i.test(f))f+=".mp4";v=B.path.replace(/[\\/]$/,"")+B.sep+f;}
  const inp=$("#"+B.target);inp.value=v;inp.dispatchEvent(new Event("input"));inp.dispatchEvent(new Event("change"));closeModal("m-browse");
  if(B.kind==="media"){const pre=B.target==="f-media"?"f":"n";$("#"+pre+"-rec").checked=$("#b-rec").checked;$("#"+pre+"-noraw").checked=$("#b-noraw").checked;}
  if(B.target==="f-media"){S.data.media_dir=v;S.data.options=S.data.options||{};S.data.options.recursive=$("#b-rec").checked;S.data.options.include_raw=!$("#b-noraw").checked;
    S.dirty=true;(async()=>{await save();await openProject(S.name);  // i file si ritrovano sotto la nuova cartella (percorso relativo)
      const L=(S.data&&S.data._local)||{};toast(L.missing?T("Cartella media cambiata: usa 🔄 Ri-analizza"):T("Cartella media cambiata: tutti i file ritrovati"),4000);})();}
  if(B.target==="n-media")countNewMedia();
  if(B.target==="n-output")checkOutput("n-output","n-outbadge",null);
};

// ---------- nuovo progetto ----------
function openNew(){
  $("#n-rec").checked=true;$("#n-noraw").checked=true;$("#n-mcount").textContent="";
  $("#n-wd").value=S.info.workdir||"";$("#n-name").value="";$("#n-media").value="";$("#n-music").value="";$("#n-output").value="";$("#n-output").placeholder=S.info.output_dir||"";$("#n-title").value="";$("#n-subtitle").value="";$("#n-outbadge").textContent="–";
  openModal("m-new");
}
$("#btn-new").onclick=openNew;
$("#n-output").addEventListener("input",()=>{clearTimeout(S._no);S._no=setTimeout(()=>checkOutput("n-output","n-outbadge",null),350);});
$("#n-media").addEventListener("change",()=>{countNewMedia();if(!$("#n-name").value){const n=$("#n-media").value.split(/[\\/]/).filter(Boolean).pop()||"progetto";$("#n-name").value=n.replace(/[^\w\-. ]+/g,"_")+".json";}});
async function createProject(){
  let name=$("#n-name").value.trim();if(!name){toast(T("Indica il nome del file .json"));return;}if(!/\.json$/i.test(name))name+=".json";
  if(!$("#n-media").value.trim()){toast(T("Scegli la cartella con foto e video"));return;}
  const options={recursive:$("#n-rec").checked,include_raw:!$("#n-noraw").checked};document.querySelectorAll("#n-opts [data-o]").forEach(i=>options[i.dataset.o]=i.type==="checkbox"?i.checked:i.value);
  const body={name,workdir:$("#n-wd").value.trim(),media_dir:$("#n-media").value.trim(),music_dir:$("#n-music").value.trim(),output:$("#n-output").value.trim(),title:$("#n-title").value.trim(),subtitle:$("#n-subtitle").value.trim(),
    min_photo_dur:+$("#n-min").value,max_photo_dur:+$("#n-max").value,max_video_dur:+$("#n-maxv").value,options};
  try{await post("/api/new-project",body);closeModal("m-new");S.name=name;S.pendingOpen=name;startPolling(T("Analisi"));await loadList(name);}catch(e){toast(e.message,4000);}
}

// ---------- runner ----------
$("#btn-reanalyze").onclick=async()=>{if(!S.name)return;await save();try{await post("/api/run",{name:S.name,mode:"reanalyze"});S.pendingOpen=S.name;startPolling(T("Ri-analisi"));}catch(e){toast(e.message);}};
$("#btn-newtl").onclick=async()=>{if(!S.name)return;await save();try{await post("/api/run",{name:S.name,mode:"new-timeline"});startPolling(T("Nuova timeline"));}catch(e){toast(e.message);}};
$("#btn-refresh").onclick=async()=>{if(!S.name)return;await save();try{await post("/api/run",{name:S.name,mode:"refresh"});S.pendingOpen=S.name;startPolling(T("Aggiornamento lista"));}catch(e){toast(e.message);}};
function refreshSummary(r,full){
  const p=[];if(r.places)p.push(T`luoghi aggiornati: ${r.places}`);if(r.renamed)p.push(T`rinominati: ${r.renamed}`);if(r.changed)p.push(T`modificati: ${r.changed}`);if(r.added)p.push(T`nuovi: ${r.added}`);if(r.removed)p.push(T`tolti: ${r.removed}`);
  if(full&&!p.length)return T("Ri-analisi completata: la timeline e le tue modifiche sono rimaste come prima");
  if(!p.length)return T("Lista già aggiornata: nessun file cambiato");
  return (full?T("Ri-analisi completata, timeline conservata. "):T("Lista aggiornata: "))+p.join(", ")+(r.reset?T`. Rotazione o ritaglio azzerati su ${r.reset} file già ruotati fuori dal programma`:"")+(r.added||r.removed?T(". Premi «⏱ Adatta foto MP3» per ricalcolare le durate"):"");
}
$("#btn-render").onclick=async()=>{
  if(!S.name)return;const mode=PREVIEW_MODE[$("#f-format").value],title=renderTitle();await save();
  if(mode){try{await post("/api/run",{name:S.name,mode});startPolling(title);}catch(e){toast(e.message);}return;}
  const j=await checkOutput();
  const go=async out=>{closeModal("m-over");try{const r=await post("/api/run",{name:S.name,mode:"render",output:out});startPolling(title);if(out!==S.data.output){$("#f-output").value=r.output;S.data.output=r.output;markDirty();}}catch(e){toast(e.message);}};
  if(j&&j.exists){$("#o-text").innerHTML=T`<code>${esc(j.path)}</code> (${j.size_mb} MB) esiste già. Vuoi sovrascriverlo o salvare come <code>${esc(j.v2_path.split(/[\\/]/).pop())}</code>?`;
    $("#o-over").onclick=()=>go(j.path);$("#o-v2").onclick=()=>go(j.v2_path);openModal("m-over");}
  else go(S.data.output||$("#f-output").value.trim());
};
function startPolling(title){
  $("#jobpanel").style.display="block";$("#jobtitle").textContent=title;$("#joblog").textContent="";$("#player").style.display="none";S.job.since=0;
  $("#btn-cancel").style.display="";clearInterval(S.job.poll);S.job.poll=setInterval(pollJob,700);pollJob();
  ["btn-refresh","btn-reanalyze","btn-newtl","btn-render"].forEach(id=>$("#"+id).disabled=true);
}
async function pollJob(){
  let j;try{j=await api("/api/job?since="+S.job.since);}catch(e){return;}
  S.job.since=j.next;const log=$("#joblog");if(j.lines.length){log.textContent+=j.lines.join("\n")+"\n";log.scrollTop=log.scrollHeight;}
  $("#jobbar").style.width=j.progress+"%";$("#jobpct").textContent=j.progress.toFixed(0)+"%";$("#jobstage").textContent=TD(j.stage);$("#jobeta").textContent=j.eta?"ETA "+j.eta:"";
  // mentre il progetto viene riscritto le modifiche andrebbero perse: la scheda si blocca fino alla fine
  $("#proj").inert=j.status==="running"&&["analyze","reanalyze","refresh"].includes(j.mode)&&j.name===S.name;
  if(j.status!=="running"){
    clearInterval(S.job.poll);$("#btn-cancel").style.display="none";["btn-refresh","btn-reanalyze","btn-newtl","btn-render"].forEach(id=>$("#"+id).disabled=false);
    if(j.status==="done"){$("#jobtitle").textContent+=" ✓";if(j.output&&j.output_exists){showVideo(j.output);checkOutput();}
      if(j.mode==="analyze"){const n=S.pendingOpen||S.name;S.dirty=false;await loadList(n);toast(T("Analisi completata"));}
      if(j.mode==="refresh"||j.mode==="reanalyze"){const n=S.pendingOpen||S.name;S.dirty=false;await loadList(n);toast(refreshSummary(j.result||{},j.mode==="reanalyze"),7000);}
      if(j.mode==="new-timeline"){if(S.dirty)await save();await loadList(j.name);toast(T`Nuova timeline salvata in ${j.name}. Il progetto di prima è rimasto com'era.`,7000);}}
    else if(j.status==="error"){$("#jobtitle").textContent+=T(" ✕ errore");log.style.display="block";}
    else if(j.status==="cancelled"){$("#jobtitle").textContent+=T(" ■ annullato");}
  }
}
function showVideo(path){
  $("#jobpanel").style.display="block";$("#player").style.display="block";const url="/api/video?path="+encodeURIComponent(path);
  const v=$("#video");v.src=url;$("#dl").href=url+"&download=1";$("#vidpath").textContent=path;closeModal("m-browse");
}
$("#btn-cancel").onclick=()=>post("/api/cancel",{}).catch(e=>toast(e.message));
$("#btn-log").onclick=()=>{const l=$("#joblog");l.style.display=l.style.display==="block"?"none":"block";};
$("#btn-closejob").onclick=()=>{$("#jobpanel").style.display="none";$("#video").pause();};
window.addEventListener("beforeunload",e=>{if(S.dirty){save();}});

// ---------- avvio ----------
buildSliders();
(async()=>{try{await openProjects();const j=await api("/api/job");if(j.status==="running"){startPolling(j.mode);}}catch(e){toast(T("Errore: ")+e.message,5000);}})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
