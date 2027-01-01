#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MontaggioVacanze - motore CLI per creare automaticamente un video MP4 delle vacanze.

Pipeline:
  1. scansione ricorsiva di foto/video, metadati EXIF/QuickTime, fuso orario GPS
  2. correzione coerenza spazio-temporale (gemelli foto/video, "teletrasporti")
  3. geolocalizzazione in italiano (GeoNames locale + POI OSM/GeoNames + mari Natural Earth)
  4. analisi AI (visi sorridenti YuNet, animali MobileNetV2, nitidezza, esposizione)
  5. deduplicazione (versioni _v1, Live Photo, raffiche) e priorita' ai video
  6. raddrizzamento orizzonte, editor non distruttivo stile Shotwell, Ken Burns
  7. mappe animate, slide iniziale/finale, overlay luogo/data, capitoli MP4
  8. musica MP3 (rimozione silenzi, normalizzazione, crossfade, beat-sync, ducking)
  9. rendering diretto NumPy -> ffmpeg (encoder GPU se disponibile)

Funziona su Linux, macOS e Windows. FFmpeg e' fornito da imageio-ffmpeg.
Compatibile con OpenCV 4.x e 5.x.
"""
from __future__ import annotations

import argparse
import bisect
import dataclasses
import datetime as _dt
import hashlib
import io
import json
import logging
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import wave
import zipfile
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageFont, ImageOps  # noqa: E402

try:
    import pillow_heif  # noqa: E402

    pillow_heif.register_heif_opener()
    HEIF_OK = True
except Exception:  # pragma: no cover - pillow-heif mancante
    HEIF_OK = False

try:
    import rawpy  # noqa: E402  (foto RAW: opzionale)

    RAW_OK = True
except Exception:  # pragma: no cover - rawpy mancante
    rawpy = None
    RAW_OK = False

try:
    import exifread  # noqa: E402  (EXIF dei RAW: opzionale)
except Exception:  # pragma: no cover
    exifread = None

try:
    from zoneinfo import ZoneInfo  # noqa: E402
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

try:
    import imageio_ffmpeg  # noqa: E402
except Exception:  # pragma: no cover
    imageio_ffmpeg = None  # type: ignore

APP_NAME = "MontaggioVacanze"
APP_VERSION = "5.20.0"
MANIFEST_VERSION = 5

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tiff", ".tif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}
# Foto RAW delle fotocamere: caricate solo su richiesta (--include-raw), servono rawpy (+ exifread per i metadati)
RAW_EXTS = {".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".rw2", ".raf", ".pef",
            ".srw", ".x3f", ".3fr", ".iiq", ".erf", ".mef", ".mos", ".mrw", ".kdc", ".dcr", ".rwl"}
AUDIO_EXTS = {".mp3"}

# Cache dedicata: la vecchia cartella condivisa (montaggio_vacanze_geodb) e' usata anche da altre versioni
# del programma, che riscrivono geonames_it.sqlite con uno schema diverso (tabella 'cities' invece di 'places').
LEGACY_CACHE_ROOT = Path.home() / ".cache" / "montaggio_vacanze_geodb"
CACHE_ROOT = Path(os.environ.get("MONTAGGIO_CACHE_DIR", Path.home() / ".cache" / "montaggio_vacanze_claude"))
MODELS_DIR = CACHE_ROOT / "models"
SCAN_CACHE_FILE = CACHE_ROOT / "scan_cache_v5.sqlite"


def _sqlite_has_table(path: Path, table: str) -> bool:
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        ok = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None
        db.close()
        return ok
    except Exception:
        return False


def seed_cache_from_legacy(dst: Path = CACHE_ROOT, src: Path = LEGACY_CACHE_ROOT) -> None:
    """Al primo avvio copia dalla vecchia cache condivisa solo i file compatibili (modelli, poligoni,
    cache di scansione, DB GeoNames con tabella 'places'), cosi' non si riscarica nulla."""
    if dst == src or not src.is_dir():
        return
    try:
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "models").mkdir(exist_ok=True)
        jobs = [(src / "models" / n, dst / "models" / n) for n in ("face_detection_yunet_2023mar.onnx", "mobilenetv2-12.onnx")]
        jobs += [(src / n, dst / "models" / n) for n in ("face_detection_yunet_2023mar.onnx", "mobilenetv2-12.onnx")]
        jobs += [(p, dst / p.name) for p in src.glob("ne_*.geojson")]
        jobs += [(src / "scan_cache_v5.sqlite", dst / "scan_cache_v5.sqlite")]
        for s, d in jobs:
            if s.is_file() and not d.exists():
                shutil.copy2(s, d)
        for name, table in (("geonames_it.sqlite", "places"), ("osm_poi_cache.sqlite", "gn_poi")):
            s, d = src / name, dst / name
            if s.is_file() and not d.exists() and _sqlite_has_table(s, table):
                shutil.copy2(s, d)
    except Exception as e:  # la cache e' solo un'ottimizzazione
        logging.getLogger("montaggio_vacanze").debug("Copia cache legacy non riuscita: %s", e)


if "MONTAGGIO_CACHE_DIR" not in os.environ:
    seed_cache_from_legacy()

TRANSITION_DUR = 0.8
TITLE_DUR = 4.0
END_DUR = 4.0
MAP_DUR = 4.0
MUSIC_CROSSFADE = 1.5
AUDIO_SR = 44100
HTTP_UA = f"{APP_NAME}/{APP_VERSION} (+https://github.com/; desktop video maker)"

# Classi OSM considerate "turistiche" per l'etichetta location_name
TOURIST_OSM_CLASSES = {"tourism", "natural", "leisure", "historic", "waterway", "man_made", "amenity", "building", "place", "boundary", "landuse", "mountain_pass"}
TOURIST_OSM_TYPES = {
    "attraction", "viewpoint", "museum", "beach", "peak", "volcano", "bay", "cape", "castle", "monument",
    "ruins", "archaeological_site", "park", "nature_reserve", "garden", "zoo", "theme_park", "aquarium",
    "gallery", "artwork", "waterfall", "glacier", "island", "islet", "lighthouse", "pier", "marina",
    "place_of_worship", "cathedral", "church", "temple", "fort", "palace", "memorial", "square",
    "national_park", "protected_area", "cliff", "cave_entrance", "spring", "lake", "hot_spring",
    "tower", "bridge", "stadium", "picnic_site", "camp_site", "fountain", "city_gate", "beach_resort",
    "wetland", "reef", "dune", "arch", "rock", "valley", "ridge", "saddle", "strait", "fjord",
}
TOURIST_FEATURE_CODES = {
    "BCH", "BCHS", "PRK", "MUS", "CSTL", "MNMT", "RUIN", "HSTS", "AMTH", "PAL", "TOWR", "LTHSE", "PIER",
    "MAR", "GDN", "ZOO", "CH", "TMPL", "MSQE", "MSTY", "PK", "PKS", "VLC", "LK", "BAY", "CAPE", "PT",
    "ISL", "ISLS", "WTRF", "GLCR", "RESV", "RESN", "CAVE", "CLF", "GRGE", "PASS", "SQR", "ARCH", "OBPT",
    "SPA", "RSRT", "THTR", "OPRA", "STDM", "BDG", "FT", "GATE", "CMTY", "ANS", "PGDA", "SHRN",
}

# Strutture ricettive: mai usate come etichetta del luogo (meglio "Quartiere, Citta'")
ACCOMMODATION_OSM_TYPES = {
    "hotel", "motel", "guest_house", "hostel", "apartment", "apartments", "chalet", "bed_and_breakfast",
    "caravan_site", "information", "house", "residential", "office", "shop", "company",
}
ACCOMMODATION_FEATURE_CODES = {"HTL", "HSTL", "MOTU", "INN", "BLDG"}
_ACCOMMODATION_RE = re.compile(
    r"(\bhotels?\b|\bh[oô]tel\b|\bb\s*&\s*b\b|\bb\s*and\s*b\b|bed\s*(and|&|e)\s*breakfast|\bguest\s*-?\s*house|"
    r"\bhostel|\bostell|\bmotel|\bapartments?\b|\bappartament|\baffittacamere|\bcasa\s+vacanz|\bcase\s+vacanz|"
    r"\bresidence\b|\binn\b|\bairbnb|\brooms?\b|\bcamere\b|\bsuites?\b|\blocanda\b|\bpensione\b|\bmin\s+stay\b)",
    re.IGNORECASE)


def is_accommodation_name(name: Optional[str]) -> bool:
    """True per nomi di hotel, B&B, ostelli, appartamenti... che non vanno mostrati come luogo."""
    return bool(name) and bool(_ACCOMMODATION_RE.search(str(name)))


LOG = logging.getLogger("montaggio_vacanze")
_FFMPEG_EXE: Optional[str] = None


# =============================================================================
#  Utility generali
# =============================================================================
def get_ffmpeg_exe() -> str:
    """Percorso dell'eseguibile ffmpeg fornito da imageio-ffmpeg."""
    global _FFMPEG_EXE
    if _FFMPEG_EXE:
        return _FFMPEG_EXE
    exe = None
    if imageio_ffmpeg is not None:
        try:
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    if not exe:
        exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg non disponibile: installa imageio-ffmpeg (./setup_venv.sh)")
    _FFMPEG_EXE = exe
    return exe


def _popen_kwargs() -> Dict[str, Any]:
    kw: Dict[str, Any] = {}
    if os.name == "nt":  # nasconde la console dei sottoprocessi su Windows
        kw["creationflags"] = 0x08000000
    return kw


def run_ffmpeg(args: Sequence[str], timeout: Optional[float] = None, input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess:
    cmd = [get_ffmpeg_exe(), "-hide_banner", "-nostdin"] + list(args)
    if input_bytes is not None:
        cmd.remove("-nostdin")
    LOG.debug("ffmpeg: %s", " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, timeout=timeout, input=input_bytes, **_popen_kwargs())


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def latlon_to_xyz(lat: Any, lon: Any) -> np.ndarray:
    """Coordinate su sfera unitaria 3D (per cKDTree)."""
    la = np.radians(np.asarray(lat, dtype=np.float64))
    lo = np.radians(np.asarray(lon, dtype=np.float64))
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], axis=-1)


def km_to_chord(km: float) -> float:
    return 2.0 * math.sin(km / 6371.0088 / 2.0)


def chord_to_km(ch: float) -> float:
    return 2.0 * 6371.0088 * math.asin(min(1.0, ch / 2.0))


def fmt_hms(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_km_it(km: float) -> str:
    """Formatta i km con il separatore delle migliaia italiano (1.234 km)."""
    return f"{int(round(km)):,}".replace(",", ".") + " km"


def ease_sin(u: float) -> float:
    u = min(1.0, max(0.0, u))
    return 0.5 - 0.5 * math.cos(math.pi * u)


def file_prefix(path: Path | str) -> str:
    """Prefisso comune per gemelli (IMG_1234.HEIC / IMG_1234.MOV / IMG_1234_v1.jpg)."""
    stem = Path(path).stem.lower()
    stem = re.sub(r"(_v\d+|[-_ ]edited|[-_]edit|[-_]modificat[ao]|\s*\(\d+\)|~\d+)$", "", stem)
    return stem


def is_v1_name(path: Path | str) -> bool:
    return bool(re.search(r"_v1$", Path(path).stem, re.IGNORECASE))


def device_label(make: Any, model: Any) -> str:
    """'Apple' + 'iPhone 13' -> 'Apple iPhone 13' (senza ripetere la marca se il modello la contiene gia')."""
    def clean(v: Any) -> str:
        if isinstance(v, bytes):
            v = v.decode("utf-8", errors="ignore")
        return re.sub(r"\s+", " ", str(v or "").replace("\x00", "")).strip()
    mk, mo = clean(make), clean(model)
    if mk and mo.lower().startswith(mk.lower()):
        return mo
    return f"{mk} {mo}".strip()


def _norm_device(d: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (d or "").lower())


def entry_folder(e: Any) -> str:
    """Cartella relativa del media (le sorgenti diverse di solito stanno in cartelle diverse)."""
    p = getattr(e, "rel_path", "") or getattr(e, "path", "")
    return str(Path(p).parent).replace("\\", "/").lower()


def same_device(a: Any, b: Any) -> Optional[bool]:
    """True/False se entrambi i dispositivi sono noti, None se almeno uno e' sconosciuto."""
    da, db = _norm_device(getattr(a, "device", "")), _norm_device(getattr(b, "device", ""))
    if not da or not db:
        return None
    return da == db


RELIABLE_TS_SOURCES = {"exif", "gps", "quicktime_creationdate"}
NAME_MATCH_MODES = ("strict", "loose", "off")


def name_twin_match(a: Any, b: Any, mode: str = "strict", tol_s: float = 300.0) -> Tuple[bool, str]:
    """Decide se due media con nome simile (IMG_1234.HEIC / IMG_1234.MOV) sono davvero lo stesso scatto.

    Con foto riunite da telefoni/fotocamere diverse lo stesso nome e' frequente e NON significa nulla,
    quindi in modalita' 'strict' (default) servono anche: stessa cartella, dispositivo compatibile,
    posizioni GPS compatibili e, se entrambi gli orari sono affidabili, orari vicini.
    'loose' = vecchio comportamento (basta il nome), 'off' = il nome non viene mai usato.
    """
    if mode == "off":
        return False, "abbinamento per nome disattivato"
    if (a.prefix or file_prefix(a.path)) != (b.prefix or file_prefix(b.path)):
        return False, "nomi diversi"
    if mode == "loose":
        return True, "stesso nome"
    if entry_folder(a) != entry_folder(b):
        return False, "cartelle diverse"
    dev = same_device(a, b)
    if dev is False:
        return False, "dispositivi diversi"
    if a.has_gps and b.has_gps and haversine_km(a.lat, a.lon, b.lat, b.lon) > 1.0:
        return False, "posizioni GPS lontane"
    if a.dt is not None and b.dt is not None:
        delta = abs((a.dt - b.dt).total_seconds())
        if a.timestamp_source in RELIABLE_TS_SOURCES and b.timestamp_source in RELIABLE_TS_SOURCES and delta > tol_s:
            return False, "orari affidabili ma distanti"
        if dev is None and delta > 26 * 3600:
            return False, "dispositivo sconosciuto e orari troppo distanti"
    return True, "stesso nome, cartella e dispositivo"


def dt_to_iso(d: Optional[_dt.datetime]) -> Optional[str]:
    return d.replace(microsecond=0).isoformat() if d else None


def iso_to_dt(s: Optional[str]) -> Optional[_dt.datetime]:
    if not s:
        return None
    try:
        d = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d.replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


UNKNOWN_DEVICE = "Dispositivo sconosciuto"


def time_device_key(e: Any) -> str:
    """Chiave usata per le correzioni d'orario per dispositivo (time_offsets nel manifest)."""
    return (getattr(e, "device", "") or "").strip() or UNKNOWN_DEVICE


def parse_time_offset(v: Any) -> float:
    """Offset in secondi da numero o stringa: 3600, "+1h", "-2h30m", "+01:30", "-0:05:30", "90m", "45s"."""
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").lower()
    sign = -1.0 if s.startswith("-") else 1.0
    s = s.lstrip("+-")
    if ":" in s:
        parts = [float(x or 0) for x in s.split(":")]
        while len(parts) < 3:
            parts.append(0.0)
        return sign * (parts[0] * 3600 + parts[1] * 60 + parts[2])
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)d)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?:in)?)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        d, h, mi, se = (float(x or 0) for x in m.groups())
        return sign * (d * 86400 + h * 3600 + mi * 60 + se)
    return sign * float(s)


def normalize_time_ranges(ranges: Any) -> List[Dict[str, Any]]:
    """time_ranges del manifest: correzioni valide per una fotocamera solo in un periodo.

    Ogni voce e' {"device", "from", "to", "offset"}; from/to si riferiscono all'orario originale della fotocamera (cosi'
    il periodo non cambia dopo la correzione), con le stesse convenzioni del filtro media: "2025-07-27" = giorno intero,
    "2025-07-27T18:30" = minuto incluso. offset 0 e' valido: in quel periodo la fotocamera era giusta."""
    out = []
    for r in ranges if isinstance(ranges, (list, tuple)) else []:
        if not isinstance(r, Mapping):
            continue
        dev, a, b = (str(r.get(k) or "").strip() for k in ("device", "from", "to"))
        try:
            off = parse_time_offset(r.get("offset"))
            lo, hi = _filter_bound(a, False), _filter_bound(b, True)
        except ValueError:
            lo = hi = None
        if not dev or (a and lo is None) or (b and hi is None) or (lo is None and hi is None):
            LOG.warning("Correzione d'orario per periodo non valida, ignorata: %s", r)
            continue
        out.append({"device": dev, "from": a, "to": b, "offset": off, "_lo": lo, "_hi": hi})
    return out


def time_correction_for(device: str, orig: Optional[_dt.datetime], offsets: Mapping[str, float],
                        ranges: Sequence[Mapping[str, Any]]) -> float:
    """Scarto (secondi) per un file della fotocamera scattato all'ora originale orig: il periodo sostituisce la correzione
    di tutta la fotocamera; se due periodi si sovrappongono vale l'ultimo. ranges viene da normalize_time_ranges."""
    if orig is not None:
        for r in reversed(ranges):
            if r["device"] == device and (r["_lo"] is None or orig >= r["_lo"]) and (r["_hi"] is None or orig <= r["_hi"]):
                return r["offset"]
    return offsets.get(device, 0.0)


def apply_time_corrections(entries: Sequence[Any], offsets: Optional[Mapping[str, Any]] = None, ranges: Any = None) -> int:
    """Applica le correzioni d'orario dell'utente in modo non distruttivo.

    timestamp_orig conserva l'orario originale; timestamp diventa timestamp_manual (se impostato) oppure
    timestamp_orig + scarto del periodo (time_ranges) o del dispositivo (time_offsets). Ritorna quanti elementi cambiano.
    """
    offs = {str(k): parse_time_offset(v) for k, v in (offsets or {}).items()}
    rngs = normalize_time_ranges(ranges)
    n = 0
    for e in entries:
        if e.kind == "map":
            continue
        if e.timestamp_orig is None:
            e.timestamp_orig = e.timestamp
        manual = iso_to_dt(e.timestamp_manual)
        base = iso_to_dt(e.timestamp_orig)
        off = time_correction_for(time_device_key(e), base, offs, rngs)
        new = manual if manual is not None else (base + _dt.timedelta(seconds=off) if base is not None and off else base)
        if new is None:
            continue
        iso = dt_to_iso(new)
        if iso != e.timestamp:
            n += 1
        e.timestamp = iso
    return n


def settle_aligned_times(entries: Sequence[Any], offsets: Mapping[str, Any], ranges: Any) -> None:
    """Dopo l'allineamento dell'analisi (gemelli, teletrasporti) timestamp_orig e' cambiato e puo' essere entrato o uscito da
    un periodo: qui si sceglie l'orario originale che, ricalcolato, porta proprio a quello allineato."""
    rngs = normalize_time_ranges(ranges)
    if not rngs:
        return
    offs = {str(k): parse_time_offset(v) for k, v in (offsets or {}).items()}
    for e in entries:
        shown, orig, dev = e.dt, iso_to_dt(e.timestamp_orig), time_device_key(e)
        if e.timestamp_source not in ALIGNED_TS_SOURCES or e.timestamp_manual or shown is None or orig is None:
            continue
        if orig + _dt.timedelta(seconds=time_correction_for(dev, orig, offs, rngs)) == shown:
            continue
        for off in [r["offset"] for r in reversed(rngs) if r["device"] == dev] + [offs.get(dev, 0.0)]:
            cand = shown - _dt.timedelta(seconds=off)
            if time_correction_for(dev, cand, offs, rngs) == off:
                e.timestamp_orig = dt_to_iso(cand)
                break
        else:  # nessun orario originale porta li': si fissa quello allineato
            e.timestamp_manual = e.timestamp


ALIGNED_TS_SOURCES = ("twin", "reanchored")  # orario dei metadati sbagliato, corretto dall'analisi


def keep_aligned_times(data: Mapping[str, Any]) -> int:
    """Manifest salvati prima della 5.14: per gli orari corretti dall'analisi timestamp_orig era ancora quello sbagliato dei
    metadati, e il render lo rimetteva. Qui diventa l'orario corretto, al netto della correzione del dispositivo."""
    n = 0
    if data.get("time_ranges"):  # salvato dalla 5.17 in poi: timestamp_orig e' gia' quello giusto
        return 0
    offs = data.get("time_offsets") or {}
    for d in data.get("entries") or []:
        if not isinstance(d, dict) or d.get("timestamp_source") not in ALIGNED_TS_SOURCES or d.get("timestamp_manual"):
            continue
        ts = iso_to_dt(d.get("timestamp"))
        if ts is None or not d.get("timestamp_orig"):
            continue
        orig = dt_to_iso(ts - _dt.timedelta(seconds=parse_time_offset(offs.get(time_device_key(
            argparse.Namespace(device=d.get("device"))), 0.0))))
        if orig != d["timestamp_orig"]:
            d["timestamp_orig"] = orig
            n += 1
    return n


def load_time_corrections(manifest_path: Optional[Path]) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]]]:
    """Dal manifest precedente: (time_offsets per dispositivo, {path: timestamp_manual}, time_ranges)."""
    if not manifest_path or not Path(manifest_path).exists():
        return {}, {}, []
    try:
        data = read_manifest_json(Path(manifest_path))
    except Exception as ex:
        LOG.warning("Manifest precedente non leggibile: %s", ex)
        return {}, {}, []
    offs = {str(k): v for k, v in (data.get("time_offsets") or {}).items() if parse_time_offset(v)}
    manual = {str(d.get("path")): d["timestamp_manual"] for d in data.get("entries", [])
              if isinstance(d, dict) and d.get("timestamp_manual") and d.get("kind") != "map"}
    ranges = [{k: r[k] for k in ("device", "from", "to", "offset")} for r in normalize_time_ranges(data.get("time_ranges"))]
    return offs, manual, ranges


def load_media_filter(manifest_path: Optional[Path], args: Optional[argparse.Namespace] = None) -> Dict[str, Any]:
    """Filtro media del manifest precedente (se c'e'), aggiornato con --date-from/--date-to/--exclude-day."""
    flt: Dict[str, Any] = {}
    if manifest_path and Path(manifest_path).exists():
        try:
            flt = dict(json.loads(Path(manifest_path).read_text(encoding="utf-8")).get("media_filter") or {})
        except Exception as ex:
            LOG.warning("Manifest precedente non leggibile: %s", ex)
    return media_filter_with_args(flt, args)


def media_filter_with_args(flt: Optional[Mapping[str, Any]], args: Optional[argparse.Namespace] = None) -> Dict[str, Any]:
    flt = dict(flt or {})
    if args is not None:
        if getattr(args, "date_from", None):
            flt["date_from"] = args.date_from
        if getattr(args, "date_to", None):
            flt["date_to"] = args.date_to
        days = [str(_dt.date.fromisoformat(d)) for d in (getattr(args, "exclude_day", None) or [])]
        if days:
            flt["exclude_days"] = sorted(set(list(flt.get("exclude_days") or []) + days))
        if days or getattr(args, "date_from", None) or getattr(args, "date_to", None):
            flt["enabled"] = True
    return normalize_media_filter(flt) if flt else {}


def load_custom_places(manifest_path: Optional[Path]) -> List[Dict[str, Any]]:
    if not manifest_path or not Path(manifest_path).exists():
        return []
    try:
        return list(json.loads(Path(manifest_path).read_text(encoding="utf-8")).get("custom_places") or [])
    except Exception:
        return []


# =============================================================================
#  Cartella dati (progetti fuori dal codice) e percorsi portabili tra PC
# =============================================================================
#  I manifest .json, i video e i backup vivono in una cartella dati separata dalla cartella del codice
#  (che resta pulita per git). I percorsi ai media possono essere scritti in forma portabile rispetto a
#  "radici media" con nome (es. FOTO -> /media/walter/HD/Foto su un PC, /mnt/nas/Foto su un altro),
#  configurate per ogni PC in studio.json (chiave media_roots) o con MONTAGGIO_MEDIA_ROOTS="FOTO=/x;MUSICA=/y".
APP_DIR = Path(__file__).resolve().parent
PORTABLE_KEYS = ("media_dir", "music_dir", "output")
_ROOT_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")


def settings_path() -> Path:
    """File delle preferenze di questo PC (cartella progetti, cartelle recenti, radici media)."""
    env = os.environ.get("MONTAGGIO_STUDIO_SETTINGS")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "montaggio_vacanze_claude" / "studio.json"


def load_settings() -> Dict[str, Any]:
    try:
        d = json.loads(settings_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d: Dict[str, Any]) -> None:
    try:
        sp = settings_path()
        sp.parent.mkdir(parents=True, exist_ok=True)
        tmp = sp.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, sp)
    except OSError:
        pass


def default_data_dir() -> Path:
    """Cartella dati: MONTAGGIO_DATA_DIR, poi data_dir in studio.json, altrimenti ~/MontaggioVacanze-dati."""
    env = os.environ.get("MONTAGGIO_DATA_DIR")
    if env:
        return Path(env).expanduser()
    st = load_settings().get("data_dir")
    if isinstance(st, str) and st.strip():
        return Path(st.strip()).expanduser()
    return Path.home() / "MontaggioVacanze-dati"


def default_projects_dir() -> Path:
    return default_data_dir() / "progetti"


def load_output_dir() -> Optional[Path]:
    """Cartella predefinita dei video finali su questo PC: MONTAGGIO_OUTPUT_DIR, poi output_dir in studio.json.
    None se non impostata: i video vanno accanto al progetto."""
    raw = os.environ.get("MONTAGGIO_OUTPUT_DIR") or load_settings().get("output_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip()).expanduser()
    return p if p.is_absolute() else None


def is_inside_code_dir(p: Any, code_dir: Optional[Path] = None) -> bool:
    """True se p e' la cartella del codice dell'app o una sua sottocartella (dove i progetti non vanno salvati)."""
    try:
        rp = Path(p).expanduser().resolve()
        cd = Path(code_dir or APP_DIR).resolve()
    except (OSError, RuntimeError):
        return False
    return rp == cd or cd in rp.parents


def normalize_media_roots(raw: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if isinstance(raw, Mapping):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        items = [(d.get("name"), d.get("path")) for d in raw if isinstance(d, Mapping)]
    else:
        items = []
    for k, v in items:
        k, v = str(k or "").strip().upper(), str(v or "").strip()
        if k and v and _ROOT_NAME_RE.match(k):
            out[k] = str(Path(v).expanduser())
    return out


def load_media_roots() -> Dict[str, str]:
    """Radici media di questo PC: studio.json (media_roots) + MONTAGGIO_MEDIA_ROOTS (vince l'ambiente)."""
    roots = normalize_media_roots(load_settings().get("media_roots"))
    env = os.environ.get("MONTAGGIO_MEDIA_ROOTS", "")
    for part in re.split(r"[;\n]", env):
        if "=" in part:
            k, v = part.split("=", 1)
            roots.update(normalize_media_roots({k: v}))
    return roots


def portable_ref(path: str, roots: Mapping[str, str]) -> Optional[Dict[str, str]]:
    """{"root": NOME, "rel": "sotto/cartella"} per il percorso, rispetto alla radice piu' specifica che lo contiene."""
    if not path:
        return None
    p = Path(path).expanduser()
    best: Optional[Tuple[int, str, str]] = None
    for name, rp in roots.items():
        r = Path(rp)
        try:
            rel = p.relative_to(r)
        except ValueError:
            continue
        depth = len(r.parts)
        if best is None or depth > best[0]:
            best = (depth, name, rel.as_posix())
    if best is None:
        return None
    return {"root": best[1], "rel": "" if best[2] == "." else best[2]}


def make_manifest_portable(data: Dict[str, Any], roots: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Prima del salvataggio: aggiunge data["portable"] con media_dir/music_dir/output relativi alle radici media.
    Un riferimento gia' presente e' conservato se il percorso non esiste su questo PC (manifest arrivato da un altro PC
    con una radice che qui non e' configurata)."""
    roots = load_media_roots() if roots is None else dict(roots)
    old = data.get("portable") if isinstance(data.get("portable"), Mapping) else {}
    new: Dict[str, Any] = {}
    for k in PORTABLE_KEYS:
        v = str(data.get(k) or "")
        ref = portable_ref(v, roots)
        if ref is None and isinstance(old.get(k), Mapping) and v and not Path(v).expanduser().exists() \
                and not (k == "output" and Path(v).expanduser().parent.is_dir()):
            ref = dict(old[k])
        if ref:
            new[k] = ref
    if new:
        data["portable"] = new
    else:
        data.pop("portable", None)
    return data


def _rebase_music(tracks: Any, music_dir: str) -> int:
    if not isinstance(tracks, list) or not music_dir or not Path(music_dir).exists():
        return 0
    by_name: Optional[Dict[str, str]] = None
    n = 0
    for t in tracks:
        if not isinstance(t, dict) or not t.get("path"):
            continue
        tp = Path(str(t["path"]))
        if tp.exists() and (Path(music_dir).is_file() or _is_under(tp, Path(music_dir))):
            continue
        if by_name is None:
            by_name = {}
            for f in list_music_files(music_dir):
                by_name.setdefault(f.name, str(f))
        name = str(t.get("name") or Path(str(t["path"])).name)
        if name in by_name and by_name[name] != str(t["path"]):
            t["path"] = by_name[name]
            n += 1
    return n


def localize_manifest_dict(data: Dict[str, Any], roots: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Dopo la lettura: adatta i percorsi del manifest a questo PC (in place, ritorna data).

    1. media_dir/music_dir/output da data["portable"] se la radice e' configurata qui;
    2. ogni foto/video che non esiste al suo percorso assoluto -> media_dir/rel_path;
    3. ogni brano musicale che non esiste -> stesso nome sotto music_dir;
    4. output in una cartella che qui non esiste -> stesso nome nella cartella video predefinita (se impostata).
    Senza radici e con media allo stesso percorso il manifest resta identico."""
    if not isinstance(data, dict):
        return data
    roots = load_media_roots() if roots is None else dict(roots)
    port = data.get("portable") if isinstance(data.get("portable"), Mapping) else {}
    changed: List[str] = []
    for k in PORTABLE_KEYS:
        ref = port.get(k)
        if not isinstance(ref, Mapping) or str(ref.get("root") or "").upper() not in roots:
            continue
        base = Path(roots[str(ref["root"]).upper()])
        rel = str(ref.get("rel") or "")
        newp = str(base / rel) if rel else str(base)
        if newp != data.get(k):
            data[k] = newp
            changed.append(k)
    out = str(data.get("output") or "")
    out_dir = load_output_dir() if out else None
    if out_dir and out_dir.is_dir() and not Path(out).expanduser().parent.is_dir():
        data["output"] = str(out_dir / re.split(r"[\\/]", out)[-1])
        changed.append("output")
    media_dir = str(data.get("media_dir") or "")
    n = 0
    if media_dir:
        md = Path(media_dir).expanduser()
        if md.is_dir():
            md = md.resolve()
        for d in data.get("entries") or []:
            if not isinstance(d, dict) or d.get("kind") == "map" or not d.get("rel_path"):
                continue
            p = str(d.get("path") or "")
            cand_p = md / str(d["rel_path"]).replace("\\", "/")
            cand = str(cand_p)
            if cand == p:
                continue
            # media_dir comanda: si ribasa se il file manca, o se sta fuori da media_dir e sotto media_dir c'e'
            if p and Path(p).exists() and (_is_under(Path(p), md) or not cand_p.exists()):
                continue
            d["path"] = cand
            n += 1
    nm = _rebase_music(data.get("music"), str(data.get("music_dir") or ""))
    if changed or n or nm:
        LOG.debug("Manifest adattato a questo PC: %s, %d media, %d brani", ",".join(changed) or "-", n, nm)
    return data


def _is_under(p: Path, base: Path) -> bool:
    try:
        p.relative_to(base)
        return True
    except ValueError:
        try:
            p.resolve().relative_to(base.resolve())
            return True
        except (ValueError, OSError):
            return False


def read_manifest_json(path: Path, localize: bool = True) -> Dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        keep_aligned_times(data)
        if localize:
            localize_manifest_dict(data)
    return data


def write_manifest_json(path: Path, data: Dict[str, Any], backup: bool = True) -> None:
    """Salvataggio atomico (con .bak) e percorsi portabili."""
    path = Path(path)
    make_manifest_portable(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        try:
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        except OSError:
            pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _looks_like_project(p: Path) -> Optional[Dict[str, Any]]:
    try:
        if p.stat().st_size > 200 * 1024 * 1024:
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(d, dict) or ("entries" not in d and d.get("app") != APP_NAME):
        return None
    return d


def find_projects(folder: Path) -> List[Path]:
    """I file .json di progetto (non altri json) direttamente dentro folder."""
    try:
        files = sorted(Path(folder).glob("*.json"))
    except OSError:
        return []
    return [p for p in files if p.is_file() and _looks_like_project(p) is not None]


def _free_dest(dst: Path) -> Path:
    if not dst.exists():
        return dst
    for i in range(2, 1000):
        cand = dst.with_name(f"{dst.stem}_{i}{dst.suffix}")
        if not cand.exists():
            return cand
    return dst.with_name(f"{dst.stem}_{int(time.time())}{dst.suffix}")


def migrate_projects(src: Path, dst: Path, move_outputs: bool = True) -> Dict[str, Any]:
    """Sposta i progetti .json (con .bak) da src (es. la cartella del codice) a dst. Se move_outputs, sposta anche i
    video/log/capitoli prodotti che stanno in src (stesso nome base dell'output) e aggiorna "output" nel manifest.
    Non sovrascrive nulla: in caso di nome gia' presente aggiunge _2, _3..."""
    src, dst = Path(src).expanduser().resolve(), Path(dst).expanduser().resolve()
    res: Dict[str, Any] = {"moved": [], "outputs": [], "errors": [], "dst": str(dst)}
    if src == dst:
        return res
    dst.mkdir(parents=True, exist_ok=True)
    for p in find_projects(src):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            target = _free_dest(dst / p.name)
            out = str(data.get("output") or "")
            if move_outputs and out:
                o = Path(out).expanduser()
                if o.parent.resolve() == src:
                    for f in sorted(src.glob(glob_escape(o.stem) + "*")):
                        if f.is_file() and not f.name.endswith(".json") and not f.name.endswith(".json.bak"):
                            nf = _free_dest(dst / f.name)
                            shutil.move(str(f), str(nf))
                            res["outputs"].append(nf.name)
                    data["output"] = str(dst / o.name)
            write_manifest_json(target, data, backup=False)
            bak = p.with_suffix(p.suffix + ".bak")
            if bak.exists():
                shutil.move(str(bak), str(target.with_suffix(target.suffix + ".bak")))
            p.unlink()
            for extra in (p.with_suffix(p.suffix + ".tmp"),):
                if extra.exists():
                    extra.unlink()
            res["moved"].append(target.name)
        except Exception as ex:  # un progetto rovinato non blocca gli altri
            res["errors"].append(f"{p.name}: {ex}")
    return res


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)


def sort_timeline(entries: List[Any]) -> List[Any]:
    """Riordina per orario; le mappe restano subito prima dell'elemento che le seguiva."""
    out_media = [e for e in entries if e.kind != "map"]
    maps_before: Dict[int, List[Any]] = defaultdict(list)
    pending: List[Any] = []
    for e in entries:
        if e.kind == "map":
            pending.append(e)
        elif pending:
            maps_before[id(e)].extend(pending)
            pending = []
    out_media.sort(key=lambda e: (e.dt or _dt.datetime.max, e.path))
    out: List[Any] = []
    for e in out_media:
        out.extend(maps_before.get(id(e), []))
        out.append(e)
    out.extend(pending)
    return out


# =============================================================================
#  Filtro media (inclusione/esclusione per data, fotocamera, tipo, cartella)
# =============================================================================
ROOT_FOLDER = "(cartella principale)"


def media_folder_key(e: Any) -> str:
    """Sottocartella del media relativa alla cartella del progetto ("" -> ROOT_FOLDER)."""
    rel = (getattr(e, "rel_path", "") or "").replace("\\", "/")
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    return parent or ROOT_FOLDER


def _filter_bound(v: Any, end: bool) -> Optional[_dt.datetime]:
    """"2025-08-10" -> inizio (o fine, se end) del giorno; "2025-08-10T14:30" -> quell'istante."""
    s = str(v or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = _dt.datetime.strptime(s, "%Y-%m-%d")
        return d + _dt.timedelta(days=1) - _dt.timedelta(microseconds=1) if end else d
    d = iso_to_dt(s.replace(" ", "T"))
    if d is not None and end and d.second == 0 and d.microsecond == 0 and len(s) <= 16:
        d = d + _dt.timedelta(seconds=59, microseconds=999999)  # "fino alle 18:30" include tutto quel minuto
    return d


def normalize_media_filter(flt: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Filtro del manifest con tutti i campi (vuoti se assenti)."""
    f = dict(flt or {})
    lst = lambda k: [str(x) for x in (f.get(k) or []) if str(x).strip()]
    ranges = []
    for r in f.get("exclude_ranges") or []:
        if isinstance(r, Mapping):
            a, b = str(r.get("from") or "").strip(), str(r.get("to") or "").strip()
        elif isinstance(r, (list, tuple)) and len(r) == 2:
            a, b = str(r[0] or "").strip(), str(r[1] or "").strip()
        else:
            continue
        if a or b:
            ranges.append({"from": a, "to": b})
    return {"enabled": f.get("enabled", True) is not False,
            "date_from": str(f.get("date_from") or "").strip(), "date_to": str(f.get("date_to") or "").strip(),
            "exclude_days": lst("exclude_days"), "exclude_ranges": ranges, "exclude_devices": lst("exclude_devices"),
            "exclude_kinds": [k for k in lst("exclude_kinds") if k in ("photo", "video")],
            "exclude_folders": lst("exclude_folders"), "exclude_undated": bool(f.get("exclude_undated"))}


def media_filter_active(flt: Optional[Mapping[str, Any]]) -> bool:
    f = normalize_media_filter(flt)
    return f["enabled"] and any(f[k] for k in ("date_from", "date_to", "exclude_days", "exclude_ranges", "exclude_devices",
                                               "exclude_kinds", "exclude_folders", "exclude_undated"))


def media_filter_reason(e: Any, flt: Optional[Mapping[str, Any]]) -> str:
    """Perche' il filtro esclude questo media ("" = passa). Mappe e media forzati dall'utente passano sempre.
    Le date usano l'orario corretto (dopo le correzioni d'orario dell'utente)."""
    if getattr(e, "kind", "") == "map" or getattr(e, "filter_override", False) or not flt:
        return ""
    f = flt if flt.get("_norm") else normalize_media_filter(flt)
    if not f["enabled"]:
        return ""
    if e.kind in f["exclude_kinds"]:
        return "tipo " + ("video" if e.kind == "video" else "foto")
    if f["exclude_devices"] and time_device_key(e) in f["exclude_devices"]:
        return "fotocamera " + time_device_key(e)
    if f["exclude_folders"] and media_folder_key(e) in f["exclude_folders"]:
        return "cartella " + media_folder_key(e)
    d = iso_to_dt(e.timestamp)
    if d is None:
        return "senza data" if f["exclude_undated"] else ""
    lo, hi = _filter_bound(f["date_from"], False), _filter_bound(f["date_to"], True)
    if lo is not None and d < lo:
        return "prima del " + lo.strftime("%d/%m/%Y %H:%M")
    if hi is not None and d > hi:
        return "dopo il " + hi.strftime("%d/%m/%Y %H:%M")
    if d.strftime("%Y-%m-%d") in f["exclude_days"]:
        return "giorno " + d.strftime("%d/%m/%Y")
    for r in f["exclude_ranges"]:
        a, b = _filter_bound(r["from"], False), _filter_bound(r["to"], True)
        if (a is None or d >= a) and (b is None or d <= b):
            return "fascia esclusa " + (a.strftime("%d/%m %H:%M") if a else "…") + "–" + (b.strftime("%d/%m %H:%M") if b else "…")
    return ""


def apply_media_filter(entries: Sequence[Any], flt: Optional[Mapping[str, Any]]) -> List[Any]:
    """Esclude (solo in memoria: include=False) i media che il filtro scarta. Ritorna gli elementi toccati,
    cosi' il chiamante puo' ripristinarli (restore_media_filter) prima di salvare il manifest."""
    if not media_filter_active(flt):
        return []
    f = {**normalize_media_filter(flt), "_norm": True}
    hit = []
    for e in entries:
        if e.include and media_filter_reason(e, f):
            e.include = False
            hit.append(e)
    return hit


def restore_media_filter(hit: Sequence[Any]) -> None:
    for e in hit:
        e.include = True


def drop_orphan_auto_maps(entries: Sequence[Any]) -> int:
    """Dopo filtri/esclusioni: le mappe automatiche senza media inclusi prima o dopo (prima della mappa
    successiva) non hanno piu' senso e vengono saltate (include=False, solo in memoria). Le mappe dell'utente restano."""
    n = 0
    seen_media = False
    for i, e in enumerate(entries):
        if e.kind != "map":
            seen_media = seen_media or e.include
            continue
        if not e.include or e.map_manual:
            continue
        after = False
        for x in entries[i + 1:]:
            if x.kind == "map":
                break
            if x.include:
                after = True
                break
        if not (seen_media and after):
            e.include = False
            n += 1
    return n


def http_get(url: str, timeout: float = 30.0, headers: Optional[Dict[str, str]] = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


_FAILED_URLS: set = set()


def download_file(urls: Sequence[str], dest: Path, min_bytes: int = 1000, timeout: float = 60.0) -> bool:
    """Scarica il primo URL funzionante in dest (scrittura atomica). Ritorna True se ok.
    Gli URL falliti non vengono ritentati nello stesso processo."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size >= min_bytes:
        return True
    for url in urls:
        if url in _FAILED_URLS:
            continue
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            LOG.info("Download %s", url)
            req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, length=1 << 20)
            if tmp.stat().st_size < min_bytes:
                raise IOError("file troppo piccolo")
            os.replace(tmp, dest)
            return True
        except Exception as e:
            LOG.warning("Download fallito (%s): %s", url, e)
            _FAILED_URLS.add(url)
            try:
                tmp.unlink()
            except OSError:
                pass
    return False


# =============================================================================
#  Font di sistema (Windows / macOS / Linux) con fallback Pillow
# =============================================================================
_FONT_CACHE: Dict[Tuple[int, bool], Any] = {}
_FONT_PATHS: Dict[bool, Optional[str]] = {}

_FONT_CANDIDATES = {
    False: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/noto/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf", "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf", "C:\\Windows\\Fonts\\segoeui.ttf", "C:\\Windows\\Fonts\\arial.ttf",
    ],
    True: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf", "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc", "C:\\Windows\\Fonts\\segoeuib.ttf", "C:\\Windows\\Fonts\\arialbd.ttf",
    ],
}


def _find_font_path(bold: bool) -> Optional[str]:
    if bold in _FONT_PATHS:
        return _FONT_PATHS[bold]
    found = None
    for p in _FONT_CANDIDATES[bold]:
        if os.path.isfile(p):
            found = p
            break
    if not found:  # ricerca generica nelle cartelle font
        dirs = [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".fonts",
                Path.home() / ".local/share/fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts"),
                Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"]
        best = None
        for d in dirs:
            if not d.is_dir():
                continue
            try:
                for f in d.rglob("*.tt[fc]"):
                    n = f.name.lower()
                    if any(k in n for k in ("dejavusans", "notosans", "liberationsans", "arial", "segoeui", "helvetica", "roboto", "opensans")):
                        if ("bold" in n or n.endswith("bd.ttf") or n.endswith("b.ttf")) == bold and "italic" not in n and "oblique" not in n:
                            found = str(f)
                            break
                        best = best or str(f)
            except Exception:
                continue
            if found:
                break
        found = found or best
    _FONT_PATHS[bold] = found
    return found


def get_font(size: int, bold: bool = False):
    key = (int(size), bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    path = _find_font_path(bold)
    font = None
    if path:
        try:
            font = ImageFont.truetype(path, int(size))
        except Exception:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=int(size))
        except TypeError:  # Pillow < 10.1
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def text_size(draw: ImageDraw.ImageDraw, text: str, font) -> Tuple[int, int]:
    try:
        b = draw.textbbox((0, 0), text, font=font)
        return b[2] - b[0], b[3] - b[1]
    except Exception:
        return int(len(text) * getattr(font, "size", 12) * 0.6), int(getattr(font, "size", 12))


def fit_text(draw: ImageDraw.ImageDraw, text: str, max_w: int, size: int, bold: bool = False, min_size: int = 12):
    s = size
    while s > min_size:
        f = get_font(s, bold)
        if text_size(draw, text, f)[0] <= max_w:
            return f
        s -= 2
    return get_font(min_size, bold)


def ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    if text_size(draw, text, font)[0] <= max_w:
        return text
    while len(text) > 3 and text_size(draw, text + "…", font)[0] > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


# =============================================================================
#  Modello dati
# =============================================================================
EDIT_FIELDS = ("rotate_deg", "straighten_deg", "adj_auto", "adj_shadows", "adj_exposure",
               "adj_contrast", "adj_saturation", "adj_temperature", "adj_sharpness", "adj_skin", "crop_rect")


def normalize_crop_rect(v: Any) -> Optional[List[float]]:
    """Ritaglio manuale [x, y, w, h] normalizzato 0..1 (sull'immagine gia' ruotata e raddrizzata).

    Accetta lista/tupla o stringa "x,y,w,h"; ritorna None se assente, non valido o se copre tutta la foto.
    """
    if v is None or v == "" or v is False:
        return None
    try:
        if isinstance(v, str):
            v = [p for p in v.replace(";", ",").split(",") if p.strip()]
        x, y, w, h = [float(t) for t in list(v)[:4]]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(t) for t in (x, y, w, h)):
        return None
    x, y = min(max(x, 0.0), 0.98), min(max(y, 0.0), 0.98)
    w, h = min(max(w, 0.02), 1.0 - x), min(max(h, 0.02), 1.0 - y)
    if x <= 0.001 and y <= 0.001 and w >= 0.998 and h >= 0.998:
        return None
    return [round(x, 5), round(y, 5), round(w, 5), round(h, 5)]


def crop_normalized(img: np.ndarray, rect: Optional[Sequence[float]], face_center=None, face_box=None):
    """Applica il ritaglio normalizzato rect e aggiorna le coordinate normalizzate dei volti."""
    r = normalize_crop_rect(rect)
    if r is None:
        return img, face_center, face_box
    h, w = img.shape[:2]
    x0, y0 = int(round(r[0] * w)), int(round(r[1] * h))
    x1, y1 = int(round((r[0] + r[2]) * w)), int(round((r[1] + r[3]) * h))
    x1, y1 = max(x0 + 2, min(w, x1)), max(y0 + 2, min(h, y1))
    out = np.ascontiguousarray(img[y0:y1, x0:x1])
    cw, ch = (x1 - x0) / w, (y1 - y0) / h
    rx, ry = x0 / w, y0 / h
    fc = None
    if face_center is not None:
        cx, cy = (float(face_center[0]) - rx) / cw, (float(face_center[1]) - ry) / ch
        fc = [cx, cy] if 0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0 else None
    fb = None
    if face_box is not None and fc is not None:
        bx, by, bw, bh = [float(t) for t in face_box]
        nx0, ny0 = max(0.0, (bx - rx) / cw), max(0.0, (by - ry) / ch)
        nx1, ny1 = min(1.0, (bx + bw - rx) / cw), min(1.0, (by + bh - ry) / ch)
        fb = [nx0, ny0, nx1 - nx0, ny1 - ny0] if nx1 > nx0 and ny1 > ny0 else None
    return out, fc, fb


@dataclass
class TimelineEntry:
    """Un elemento della timeline (foto, video o mappa), serializzato in manifest.json."""
    id: str = ""
    kind: str = "photo"  # photo | video | map
    path: str = ""
    rel_path: str = ""
    # firma del file al momento dell'analisi: "Aggiorna lista" la confronta per capire che cosa e' cambiato
    file_size: int = 0
    file_mtime: float = 0.0
    timestamp: Optional[str] = None  # ISO, ora locale del luogo
    timestamp_source: str = ""
    # correzioni orario non distruttive (fotocamera con orologio sbagliato)
    timestamp_orig: Optional[str] = None  # orario letto dai metadati, prima delle correzioni dell'utente
    timestamp_manual: Optional[str] = None  # orario impostato a mano (vince sulla correzione per dispositivo)
    lat: Optional[float] = None
    lon: Optional[float] = None
    location_name: str = ""
    city_name: str = ""
    country: str = ""
    district: str = ""  # quartiere / rione / frazione
    subdivision: str = ""  # municipio / circoscrizione
    location_source: str = ""  # gps | gemello | dedotto_tempo | "" (sconosciuto)
    gps_accuracy_m: Optional[float] = None  # precisione orizzontale dichiarata dal dispositivo
    device: str = ""  # marca/modello della fotocamera o del telefono (EXIF / tag QuickTime)
    include: bool = True
    duration: float = 0.0
    note: str = ""
    ai_note: str = ""
    user_edits: List[str] = field(default_factory=list)
    width: int = 0
    height: int = 0
    is_vertical: bool = False
    is_v1: bool = False
    prefix: str = ""
    # analisi AI
    quality_score: float = 0.0
    sharpness: float = 0.0
    exposure: float = 0.0
    face_count: int = 0
    smile_score: float = 0.0
    animal_prob: float = 0.0
    face_center: Optional[List[float]] = None  # normalizzato [x, y]
    face_box: Optional[List[float]] = None  # normalizzato [x, y, w, h]
    dhash: str = ""
    auto_tilt_deg: float = 0.0
    # video
    video_duration: float = 0.0
    video_start: float = 0.0
    video_end: float = 0.0
    has_audio: bool = False
    # editor Shotwell (non distruttivo)
    rotate_deg: int = 0  # rotazione oraria di 90 in 90, per foto e video
    straighten_deg: float = 0.0
    adj_auto: Optional[bool] = None
    adj_shadows: float = 0.0
    adj_exposure: float = 0.0
    adj_contrast: float = 0.0
    adj_saturation: float = 0.0
    adj_temperature: float = 0.0
    adj_sharpness: float = 0.0  # nitidezza, 0..1
    adj_skin: float = 0.0  # ammorbidisce la pelle dei visi, 0..1
    crop_rect: Optional[List[float]] = None  # ritaglio manuale [x, y, w, h] normalizzato, dopo rotazione/raddrizzamento
    # mappe
    map_from: Optional[Dict[str, Any]] = None
    map_to: Optional[Dict[str, Any]] = None
    distance_km: float = 0.0
    map_manual: bool = False  # mappa inserita a mano dall'utente (sopravvive alla ri-analisi, resa anche con --no-map)
    filter_override: bool = False  # forzata nel video anche se il filtro media (media_filter) la escluderebbe

    @property
    def dt(self) -> Optional[_dt.datetime]:
        return iso_to_dt(self.timestamp)

    def set_dt(self, d: Optional[_dt.datetime]) -> None:
        self.timestamp = dt_to_iso(d)

    def align_dt(self, d: _dt.datetime, source: str) -> None:
        """Corregge un orario sbagliato nei metadati: la correzione deve restare quando gli orari si ricalcolano da
        timestamp_orig (render, modifica degli orari nella web app), quindi si sposta anche quello."""
        base, shown = iso_to_dt(self.timestamp_orig), self.dt
        if base is not None:
            self.timestamp_orig = dt_to_iso(d - (shown - base if shown is not None else _dt.timedelta(0)))
        self.set_dt(d)
        self.timestamp_source = source

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None

    def add_note(self, text: str) -> None:
        if text and text not in self.note:
            self.note = (self.note + " | " + text) if self.note else text

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "TimelineEntry":
        names = {f.name for f in dataclasses.fields(cls)}
        kw = {k: v for k, v in d.items() if k in names}
        e = cls(**kw)
        e.rotate_deg = int(e.rotate_deg or 0) % 360
        if e.rotate_deg not in (0, 90, 180, 270):
            e.rotate_deg = int(round(e.rotate_deg / 90.0)) * 90 % 360
        for k in ("straighten_deg", "adj_shadows", "adj_exposure", "adj_contrast", "adj_saturation", "adj_temperature", "adj_sharpness", "adj_skin", "duration"):
            try:
                setattr(e, k, float(getattr(e, k) or 0.0))
            except (TypeError, ValueError):
                setattr(e, k, 0.0)
        e.adj_shadows = float(np.clip(e.adj_shadows, -0.5, 1.0))
        e.adj_skin = float(np.clip(e.adj_skin, 0.0, 1.0))
        e.adj_sharpness = float(np.clip(e.adj_sharpness, 0.0, 1.0))
        for k in ("adj_exposure", "adj_contrast", "adj_saturation", "adj_temperature"):
            setattr(e, k, float(np.clip(getattr(e, k), -1.0, 1.0)))
        e.straighten_deg = float(np.clip(e.straighten_deg, -15.0, 15.0))
        e.crop_rect = normalize_crop_rect(e.crop_rect)
        if e.adj_auto not in (None, True, False):
            e.adj_auto = bool(e.adj_auto)
        return e

    def resolved_path(self, media_dir: Optional[str] = None) -> Path:
        p = Path(self.path)
        if p.exists() or not media_dir or not self.rel_path:
            return p
        alt = Path(media_dir) / self.rel_path
        return alt if alt.exists() else p


def _get_edit(edits: Any, name: str, default: Any = None) -> Any:
    if edits is None:
        return default
    if isinstance(edits, Mapping):
        v = edits.get(name, default)
    else:
        v = getattr(edits, name, default)
    return default if v is None and name != "adj_auto" else v


# =============================================================================
#  Caricamento immagini, raddrizzamento e editor non distruttivo (Shotwell sync)
# =============================================================================
def load_image_rgb(path: Path | str, max_side: Optional[int] = None) -> np.ndarray:
    """Carica una foto (anche HEIC e RAW) applicando l'orientamento EXIF. Ritorna RGB uint8."""
    if Path(path).suffix.lower() in RAW_EXTS:
        return load_raw_rgb(path, max_side)
    with Image.open(path) as im:
        try:
            if max_side and hasattr(im, "draft") and im.format == "JPEG":
                im.draft("RGB", (max_side, max_side))
        except Exception:
            pass
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (0, 0, 0))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            else:
                im = im.convert("RGB")
        if max_side and max(im.size) > max_side:
            im.thumbnail((max_side, max_side), Image.LANCZOS)
        return np.asarray(im, dtype=np.uint8).copy()


_RAW_FLIP_ROT = {3: 180, 5: 90, 6: 270}  # LibRaw sizes.flip -> rotazione antioraria (PIL) per raddrizzare


def load_raw_rgb(path: Path | str, max_side: Optional[int] = None) -> np.ndarray:
    """Foto RAW: usa l'anteprima JPEG incorporata se abbastanza grande (veloce, colori della fotocamera),
    altrimenti sviluppa il RAW con LibRaw (rawpy)."""
    if not RAW_OK:
        raise RuntimeError("Per le foto RAW serve rawpy: rilancia setup_venv.sh")
    need = int(max_side or 0)
    with rawpy.imread(str(path)) as raw:
        flip = int(getattr(raw.sizes, "flip", 0) or 0)
        im: Optional[Image.Image] = None
        try:
            th = raw.extract_thumb()
            if th.format == rawpy.ThumbFormat.JPEG:
                cand = Image.open(io.BytesIO(th.data))
                cand.load()
                if max(cand.size) >= max(need, 1600) or (need and max(cand.size) >= need):
                    has_orient = (cand.getexif() or {}).get(274, 1) != 1
                    im = ImageOps.exif_transpose(cand)
                    if not has_orient and flip in _RAW_FLIP_ROT:
                        im = im.rotate(_RAW_FLIP_ROT[flip], expand=True)
        except Exception:
            im = None
        if im is None:  # sviluppo completo (postprocess applica gia' la rotazione)
            half = bool(need) and need * 2 <= min(raw.sizes.width, raw.sizes.height)
            arr = raw.postprocess(use_camera_wb=True, half_size=half, no_auto_bright=False, output_bps=8)
            im = Image.fromarray(arr)
    im = im.convert("RGB")
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    return np.asarray(im, dtype=np.uint8).copy()


def transform_face_coords_for_rot(face_center: Optional[Sequence[float]], face_box: Optional[Sequence[float]],
                                  rot_deg: int) -> Tuple[Optional[List[float]], Optional[List[float]]]:
    """Trasforma coordinate normalizzate [0..1] di centro/box volto per una rotazione oraria di rot_deg (0/90/180/270)."""
    rot = int(rot_deg or 0) % 360

    def tp(x: float, y: float) -> Tuple[float, float]:
        if rot == 90:
            return 1.0 - y, x
        if rot == 180:
            return 1.0 - x, 1.0 - y
        if rot == 270:
            return y, 1.0 - x
        return x, y

    fc = None
    if face_center is not None:
        fc = list(tp(float(face_center[0]), float(face_center[1])))
    fb = None
    if face_box is not None:
        x, y, w, h = [float(v) for v in face_box]
        pts = [tp(x, y), tp(x + w, y), tp(x, y + h), tp(x + w, y + h)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        fb = [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]
    return fc, fb


def rotate_image_90(img: np.ndarray, rot_deg: int) -> np.ndarray:
    """Rotazione oraria esatta di 0/90/180/270 gradi."""
    rot = int(rot_deg or 0) % 360
    if rot == 0:
        return img
    k = {90: -1, 180: 2, 270: 1}[rot]
    return np.ascontiguousarray(np.rot90(img, k))


def safe_crop_scale(w: int, h: int, angle_deg: float) -> float:
    """Fattore di scala del massimo rettangolo (stesso aspect) interno all'immagine ruotata."""
    a = math.radians(abs(angle_deg))
    c, s = math.cos(a), math.sin(a)
    return min(w / (w * c + h * s), h / (w * s + h * c))


def rotate_and_crop_safe(img: np.ndarray, angle_deg: float, face_center=None, face_box=None,
                         return_coords: bool = False):
    """Ruota (antiorario, convenzione OpenCV) e ritaglia l'interno garantendo zero bordi neri."""
    if abs(angle_deg) < 1e-3:
        return (img, face_center, face_box) if return_coords else img
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), float(angle_deg), 1.0)
    rotated = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
    s = safe_crop_scale(w, h, angle_deg) * 0.995
    cw, ch = max(2, int(math.floor(w * s))), max(2, int(math.floor(h * s)))
    x0, y0 = (w - cw) // 2 + 1, (h - ch) // 2 + 1
    cw, ch = min(cw, w - x0 - 1), min(ch, h - y0 - 1)
    out = np.ascontiguousarray(rotated[y0:y0 + ch, x0:x0 + cw])
    if not return_coords:
        return out

    def tp(xn: float, yn: float) -> Tuple[float, float]:
        px, py = xn * w, yn * h
        nx = M[0, 0] * px + M[0, 1] * py + M[0, 2]
        ny = M[1, 0] * px + M[1, 1] * py + M[1, 2]
        return float(np.clip((nx - x0) / cw, 0, 1)), float(np.clip((ny - y0) / ch, 0, 1))

    fc = list(tp(*face_center[:2])) if face_center is not None else None
    fb = None
    if face_box is not None:
        x, y, bw, bh = face_box
        pts = [tp(x, y), tp(x + bw, y), tp(x, y + bh), tp(x + bw, y + bh)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        fb = [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]
    return out, fc, fb


TILT_ALGO_VERSION = 2  # da incrementare quando cambia la stima: le analisi in cache ricalcolano solo l'inclinazione


def _detect_line_segments(gray: np.ndarray) -> np.ndarray:
    """Segmenti rettilinei (N, 4) come x1, y1, x2, y2: LSD (preciso a frazioni di grado), altrimenti Canny + HoughLinesP.

    Compatibile OpenCV 4 ((N,1,4)) e 5 ((N,4)) grazie a reshape(-1, 4).
    """
    try:
        lines = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD).detect(gray)[0]
    except (AttributeError, cv2.error):  # LSD assente in alcune versioni di OpenCV 4
        lines = cv2.HoughLinesP(cv2.Canny(gray, 50, 150), 1, np.pi / 720.0, threshold=40, minLineLength=30, maxLineGap=12)
    return np.zeros((0, 4)) if lines is None else np.asarray(lines, dtype=np.float64).reshape(-1, 4)


def _fit_tilt(angles: np.ndarray, pos: np.ndarray, weights: np.ndarray, sigma: float = 0.7) -> Dict[str, float]:
    """Adatta angolo = tilt + persp * pos (pos = -0.5..0.5 nel fotogramma) in modo robusto.

    'persp' assorbe la convergenza prospettica (palazzi ripresi dal basso, facciate di scorcio), che altrimenti
    verrebbe scambiata per inclinazione della fotocamera.
    """
    tilts, persps = np.arange(-9.0, 9.01, 0.25), np.arange(-24.0, 24.1, 2.0)
    res = angles[None, None, :] - tilts[:, None, None] - persps[None, :, None] * pos[None, None, :]
    score = (np.exp(-(res / sigma) ** 2) * weights).sum(axis=2)
    score *= (1 - 0.006 * np.abs(persps))[None, :] * (1 - 0.015 * np.abs(tilts))[:, None]
    i, j = np.unravel_index(int(np.argmax(score)), score.shape)
    t, k = float(tilts[i]), float(persps[j])
    for _ in range(3):  # rifinitura ai minimi quadrati pesati
        w = weights * np.exp(-((angles - t - k * pos) / sigma) ** 2)
        sw, reg = w.sum(), 0.02 * w.sum()
        if sw < 1e-6:
            break
        a = np.array([[sw, (w * pos).sum()], [(w * pos).sum(), (w * pos * pos).sum() + reg]])
        t, k = (float(v) for v in np.linalg.solve(a, np.array([(w * angles).sum(), (w * pos * angles).sum() + reg * k])))
    inl = np.abs(angles - t - k * pos) < 1.2 * sigma
    return {"tilt": t, "persp": k, "count": int(inl.sum()), "length": float(weights[inl].sum()),
            "share": float(weights[inl].sum() / weights.sum()),
            "balance": float(min(weights[inl & (pos < 0)].sum(), weights[inl & (pos > 0)].sum()) / max(weights[inl].sum(), 1e-6))}


def _find_skyline(gray: np.ndarray, segs: np.ndarray, angles: np.ndarray, lengths: np.ndarray) -> Optional[Dict[str, float]]:
    """Cerca la linea quasi orizzontale piu' simile a un orizzonte: lunga (anche a tratti) e con cielo liscio sopra."""
    h, w = gray.shape[:2]
    diag = math.sqrt(h * w)
    mx, my = (segs[:, 0] + segs[:, 2]) / 2, (segs[:, 1] + segs[:, 3]) / 2
    x0, x1 = np.minimum(segs[:, 0], segs[:, 2]), np.maximum(segs[:, 0], segs[:, 2])
    cands: List[Tuple[float, float, float]] = []  # (copertura, pendenza, y al centro)
    for j in np.argsort(-lengths)[:25]:
        slope = math.tan(math.radians(angles[j]))
        same = np.zeros(len(segs), bool)
        for _ in range(2):  # raccoglie i segmenti allineati e riadatta la retta
            near = (np.abs(my - my[j] - (mx - mx[j]) * slope) < 0.008 * diag) & \
                   (np.abs(angles - math.degrees(math.atan(slope))) < 2.5)
            if near.sum() < 1:
                break
            same = near
            if near.sum() < 2:
                break
            s, sw = segs[near], np.sqrt(np.tile(lengths[near], 2))
            slope = float(np.polyfit(np.r_[s[:, 0], s[:, 2]], np.r_[s[:, 1], s[:, 3]], 1, w=sw)[0])
        covered = np.zeros(w + 1, bool)
        for a, b in zip(x0[same], x1[same]):
            covered[int(max(0, a)):int(b) + 1] = True
        cands.append((float(covered.mean()), slope, float(my[j] + (w / 2 - mx[j]) * slope)))
    texture = np.abs(cv2.Laplacian(cv2.GaussianBlur(gray, (3, 3), 0), cv2.CV_32F)) > 6
    rows, cols = np.arange(h)[:, None], np.arange(w)
    best = None
    kept: List[Tuple[float, float, float]] = []
    for cov, slope, yc in sorted(cands, reverse=True):
        if cov < 0.3 or len(kept) >= 8:
            break
        if any(abs(yc - ky) <= 0.012 * h and abs(slope - ks) <= 0.01 for _, ks, ky in kept):
            continue
        kept.append((cov, slope, yc))
        above = rows < yc + (cols - w / 2) * slope - 4
        if above.sum() < 50 or not 0.05 < yc / h < 0.95:
            continue
        cand = {"tilt": math.degrees(math.atan(slope)), "coverage": cov, "texture_above": float(texture[above].mean())}
        if best is None or cov - 1.5 * cand["texture_above"] > best["coverage"] - 1.5 * best["texture_above"]:
            best = cand
    return best


def estimate_horizon_tilt_deg(img: np.ndarray, min_deg: float = 0.7, max_deg: float = 7.5) -> float:
    """Stima l'inclinazione della foto da orizzonte, linee verticali e linee orizzontali.

    Ritorna l'angolo (gradi, convenzione OpenCV antioraria) da passare a rotate_and_crop_safe per raddrizzare la
    foto, oppure 0.0 se l'inclinazione e' fuori da [min_deg, max_deg] o incerta. Una linea isolata (battigia, tetto,
    bordo di una strada) non basta: serve un orizzonte lungo con cielo liscio sopra, oppure un gruppo di verticali
    coerenti, oppure due indizi indipendenti concordi. Se orizzonte e verticali si contraddicono la foto non si tocca.
    """
    if img is None or img.size == 0:
        return 0.0
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if img.ndim == 3 else img
    scale = 640.0 / max(gray.shape[:2])
    if scale < 1.0:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    h, w = gray.shape[:2]
    diag = math.sqrt(h * w)
    segs = _detect_line_segments(gray)
    dx, dy = segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1]
    lengths = np.hypot(dx, dy)
    ok = lengths > 0.035 * diag
    segs, dx, dy, lengths = segs[ok], dx[ok], dy[ok], lengths[ok]
    angles = (np.degrees(np.arctan2(dy, dx)) + 90.0) % 180.0 - 90.0  # -90..90, 0 = orizzontale
    from_vertical = angles % 180.0 - 90.0
    is_v, is_h = np.abs(from_vertical) < 18.0, np.abs(angles) < 14.0

    vert = horiz = sky = None
    if is_v.sum() >= 3:
        vert = _fit_tilt(from_vertical[is_v], (segs[is_v, 0] + segs[is_v, 2]) / (2.0 * w) - 0.5, lengths[is_v] / diag)
    if is_h.any():
        horiz = _fit_tilt(angles[is_h], (segs[is_h, 1] + segs[is_h, 3]) / (2.0 * h) - 0.5, lengths[is_h] / diag)
        sky = _find_skyline(gray, segs[is_h], angles[is_h], lengths[is_h])

    def usable(f: Optional[Dict[str, float]]) -> bool:  # indizio debole: vale solo se confermato da un altro
        if f is None or f["count"] < 3 or f["length"] < 0.5:
            return False
        # con prospettiva forte il valore al centro e' attendibile solo se le linee stanno da entrambi i lati
        return abs(f["persp"]) <= 4.0 or (abs(f["persp"]) <= 14.0 and f["balance"] >= 0.25 and f["share"] >= 0.6)

    sky_ok = sky is not None and sky["coverage"] >= max(0.6, 0.5 + sky["texture_above"]) and \
        sky["texture_above"] <= 0.2
    vert_ok = usable(vert) and vert["count"] >= 6 and vert["length"] >= 1.0 and vert["share"] >= 0.45
    if sky_ok:
        if vert_ok and abs(sky["tilt"] - vert["tilt"]) > 1.5:
            return 0.0
        tilt = sky["tilt"]
    elif usable(vert) and sky is not None and abs(sky["tilt"] - vert["tilt"]) <= 1.0:
        tilt = (sky["tilt"] + vert["tilt"]) / 2.0
    elif usable(vert) and usable(horiz) and abs(horiz["tilt"] - vert["tilt"]) <= 1.0:
        tilt = (horiz["tilt"] + vert["tilt"]) / 2.0
    elif vert_ok:
        tilt = vert["tilt"]
    else:
        return 0.0
    if abs(tilt) < min_deg or abs(tilt) > max_deg:
        return 0.0
    return round(float(tilt), 2)


def _auto_levels(f: np.ndarray, lo_pct: float = 0.5, hi_pct: float = 99.5, strength: float = 0.45) -> np.ndarray:
    lum = f @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    sample = lum[::4, ::4] if lum.size > 400000 else lum
    lo, hi = np.percentile(sample, [lo_pct, hi_pct])
    if hi - lo < 0.05:
        return f
    stretched = np.clip((f - lo) / (hi - lo), 0.0, 1.0)
    return f * (1 - strength) + stretched * strength


def _clahe_soft(f: np.ndarray, clip: float = 1.6, mix: float = 0.5) -> np.ndarray:
    u8 = np.clip(f * 255.0, 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(u8, cv2.COLOR_RGB2LAB)
    clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(8, 8))
    l2 = clahe.apply(lab[:, :, 0])
    lab[:, :, 0] = np.clip(lab[:, :, 0] * (1 - mix) + l2 * mix, 0, 255).astype(np.uint8)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2RGB).astype(np.float32) / 255.0


def apply_shadows_curve(f: np.ndarray, amount: float) -> np.ndarray:
    """Schiarisce (amount>0) o scurisce (amount<0) le ombre con peso w=(1-L)^2.2 senza bruciare le alte luci."""
    if abs(amount) < 1e-4:
        return f
    lum = f @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    w = np.power(np.clip(1.0 - lum, 0.0, 1.0), 2.2)
    if amount > 0:
        new_l = lum + amount * 0.5 * w * (1.0 - lum)
    else:
        new_l = lum * (1.0 + amount * 0.8 * w)
    return np.clip(f + (new_l - lum)[..., None], 0.0, 1.0)


_FACE_FINDER: Optional["YuNetSmileFaceDetector"] = None
_FACE_FINDER_LOCK = threading.Lock()
SKIN_MIN_FACE = 0.03  # visi piu' stretti del 3% del lato lungo: non si toccano, perderebbero solo dettaglio


def face_finder(offline: bool = False) -> "YuNetSmileFaceDetector":
    """Rilevatore di volti condiviso (render e web app), creato al primo uso."""
    global _FACE_FINDER
    with _FACE_FINDER_LOCK:
        # se mancava il modello si riprova quando un'analisi lo ha scaricato, senza riavviare la web app
        if _FACE_FINDER is None or (not _FACE_FINDER.available and (MODELS_DIR / YUNET_FILE).exists()):
            _FACE_FINDER = YuNetSmileFaceDetector(MODELS_DIR, offline)
        return _FACE_FINDER


def find_faces_to_soften(img: np.ndarray) -> List[Dict[str, Any]]:
    """Volti abbastanza grandi da ammorbidire, cercati a risoluzione doppia rispetto all'analisi."""
    h, w = img.shape[:2]
    finder = face_finder()
    if not finder.available:
        return []
    return [f for f in finder.detect(img, max_side=1280, min_area=0.0) if f["box"][2] * w >= SKIN_MIN_FACE * max(h, w)]


def _soften_face(roi: np.ndarray, face_w: float, pts: np.ndarray, center: Tuple[float, float], size: Tuple[float, float],
                 amount: float) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Ammorbidisce la pelle di un volto. roi RGB uint8, pts = occhio, occhio, naso, bocca, bocca (pixel della roi).

    Ritorna la roi e la maschera 0..1 della pelle toccata (None se non e' stata riconosciuta)."""
    h, w = roi.shape[:2]
    # dimensione di lavoro fissa: stesso aspetto nell'anteprima e nel video, a qualunque risoluzione
    k = min(1.0, 320.0 / face_w)
    small = cv2.resize(roi, (max(2, round(w * k)), max(2, round(h * k))), interpolation=cv2.INTER_AREA) if k < 1 else roi
    sh, sw = small.shape[:2]
    fw, p = face_w * k, pts * k
    (cx, cy), (bw, bh) = (center[0] * k, center[1] * k), (size[0] * k, size[1] * k)
    eye_a, eye_b, nose, mouth_a, mouth_b = p
    eyes, mouth = (eye_a + eye_b) / 2, (mouth_a + mouth_b) / 2
    down = mouth - eyes
    angle = math.degrees(math.atan2(-down[0], down[1])) if np.hypot(*down) > 1 else 0.0
    rad = math.radians(angle)
    ux, uy = np.array([math.cos(rad), math.sin(rad)]), np.array([-math.sin(rad), math.cos(rad)])

    def ellipse(c, ax: float, ay: float, value: float, mask: np.ndarray) -> None:
        cv2.ellipse(mask, (int(round(c[0])), int(round(c[1]))), (max(1, int(ax)), max(1, int(ay))), angle, 0, 360, value, -1)

    # forma del viso meno occhi, sopracciglia, narici e bocca
    shape = np.zeros((sh, sw), np.float32)
    ellipse((cx, cy), bw * 0.56, bh * 0.56, 1.0, shape)
    shape = cv2.GaussianBlur(shape, (0, 0), max(0.8, fw * 0.05))
    keep = np.zeros((sh, sw), np.float32)
    for e in (eye_a, eye_b):
        ellipse(e, fw * 0.16, fw * 0.085, 1.0, keep)
        ellipse(e - uy * fw * 0.13, fw * 0.19, fw * 0.06, 1.0, keep)
    ellipse(nose + uy * fw * 0.05, fw * 0.12, fw * 0.05, 1.0, keep)
    ellipse(mouth, max(np.linalg.norm(mouth_b - mouth_a) * 0.62, fw * 0.16), fw * 0.13, 1.0, keep)
    keep = cv2.GaussianBlur(keep, (0, 0), max(0.6, fw * 0.02))

    # colore della pelle di questa persona, preso dalle guance: barba, capelli, occhiali e sfondo restano fuori
    lab = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2LAB), (0, 0), max(0.6, fw * 0.012)).astype(np.float32)
    cheeks = np.zeros((sh, sw), np.float32)
    for m, e in ((mouth_a, eye_a), (mouth_b, eye_b)):
        ellipse(e * 0.5 + m * 0.5, fw * 0.08, fw * 0.08, 1.0, cheeks)
    sel = lab[(cheeks > 0) & (keep < 0.5)]
    if len(sel) < 5:
        return roi, None
    med = np.median(sel, axis=0)
    spread = np.maximum(np.median(np.abs(sel - med), axis=0) * 1.5, (30.0, 7.0, 7.0))
    dist = np.sqrt((((lab - med) / spread) ** 2).sum(axis=2))
    skin = np.clip((3.0 - dist) / 1.2, 0.0, 1.0)
    mask = cv2.GaussianBlur(shape * skin * (1.0 - keep), (0, 0), max(0.6, fw * 0.012))

    smooth = small
    for _ in range(2):
        smooth = cv2.bilateralFilter(smooth, 0, 18.0 + 22.0 * amount, max(1.0, fw * 0.022))
    # due correzioni: macchie e rughe (bassa risoluzione) e pori (il dettaglio perso rimpicciolendo)
    a = 0.9 * min(1.0, amount * 1.15)
    delta = smooth.astype(np.float32) - small.astype(np.float32)
    f = roi.astype(np.float32)
    if k < 1:
        delta = cv2.resize(delta, (w, h), interpolation=cv2.INTER_LINEAR)
        mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_LINEAR)
        delta += 0.8 * (cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32) - f)
    return np.clip(f + delta * (mask * a)[..., None] + 0.5, 0, 255).astype(np.uint8), mask


def soften_faces(img: np.ndarray, amount: float, skin: Optional[np.ndarray] = None) -> np.ndarray:
    """Leviga la pelle dei visi (0 = niente, 1 = massimo) lasciando nitidi occhi, bocca, capelli e sfondo.

    skin (float32, alto x largo come img), se dato, riceve la maschera 0..1 della pelle levigata."""
    amount = float(np.clip(amount, 0.0, 1.0))
    if amount < 0.005:
        return img
    h, w = img.shape[:2]
    out = img
    for face in find_faces_to_soften(img):
        x, y, bw, bh = [v * s for v, s in zip(face["box"], (w, h, w, h))]
        mx, my = bw * 0.35, bh * 0.35
        x0, y0, x1, y1 = int(max(0, x - mx)), int(max(0, y - my)), int(min(w, x + bw + mx)), int(min(h, y + bh + my))
        if x1 - x0 < 8 or y1 - y0 < 8:
            continue
        if out is img:
            out = img.copy()
        pts = np.array(face["points"], np.float64) * (w, h) - (x0, y0)
        out[y0:y1, x0:x1], mask = _soften_face(out[y0:y1, x0:x1], bw, pts, (x + bw / 2 - x0, y + bh / 2 - y0), (bw, bh), amount)
        if skin is not None and mask is not None:
            np.maximum(skin[y0:y1, x0:x1], mask, out=skin[y0:y1, x0:x1])
    return out


def sharpen_image(img: np.ndarray, amount: float, protect: Optional[np.ndarray] = None) -> np.ndarray:
    """Nitidezza (0 = niente, 1 = massimo): rafforza i dettagli della luminanza, non i colori.

    Raggio proporzionale all'immagine, cosi' anteprima e video si somigliano. Le zone lisce (cielo, grana) restano
    come sono e i bordi non superano di molto i toni vicini, per non creare aloni. protect 0..1 = zone da risparmiare.
    """
    amount = float(np.clip(amount, 0.0, 1.0))
    if amount < 0.005:
        return img
    sigma = max(img.shape[:2]) / 1600.0
    gain = 2.4 * amount
    if sigma < 0.5:  # miniature: quel dettaglio e' piu' piccolo di un pixel
        gain, sigma = gain * sigma / 0.5, 0.5
    lum = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
    detail = lum - cv2.GaussianBlur(lum, (0, 0), sigma)
    energy = cv2.GaussianBlur(detail * detail, (0, 0), 2.0 * sigma)
    energy *= energy
    delta = detail * (gain * energy / (energy + 2.0 ** 4))
    kernel = np.ones((2 * int(math.ceil(sigma)) + 1,) * 2, np.uint8)
    over = 10.0 * amount  # quanto si puo' uscire dai toni vicini (su 255)
    delta = np.clip(delta, cv2.erode(lum, kernel) - over - lum, cv2.dilate(lum, kernel) + over - lum)
    if protect is not None:
        delta *= 1.0 - protect
    return np.clip(img.astype(np.float32) + delta[..., None] + 0.5, 0, 255).astype(np.uint8)


def apply_photo_edits_and_enhance(img: np.ndarray, edits: Any = None, face_center=None, face_box=None,
                                  is_v1: Optional[bool] = None, straighten: bool = True, crop: bool = True):
    """Applica in modo non distruttivo i parametri del manifest (stesso codice per render e web app).

    Ordine: rotate_deg (90/180/270 + coordinate volti) -> straighten_deg (ritaglio sicuro) ->
    crop_rect (ritaglio manuale) -> adj_skin (pelle dei visi) -> miglioramento automatico (adj_auto) -> ombre -> esposizione -> contrasto -> saturazione -> temperatura -> nitidezza (tranne la pelle ammorbidita).
    Ritorna (immagine RGB uint8, face_center, face_box) con coordinate normalizzate aggiornate.
    """
    if is_v1 is None:
        is_v1 = bool(_get_edit(edits, "is_v1", False))
    rot = int(_get_edit(edits, "rotate_deg", 0) or 0) % 360
    out = img
    fc, fb = face_center, face_box
    if rot in (90, 180, 270):
        out = rotate_image_90(out, rot)
        fc, fb = transform_face_coords_for_rot(fc, fb, rot)
    st = float(_get_edit(edits, "straighten_deg", 0.0) or 0.0)
    if straighten and abs(st) >= 0.05:
        out, fc, fb = rotate_and_crop_safe(out, st, fc, fb, return_coords=True)
    if crop:
        out, fc, fb = crop_normalized(out, _get_edit(edits, "crop_rect", None), fc, fb)
    skin_amount = float(np.clip(_get_edit(edits, "adj_skin", 0.0) or 0.0, 0.0, 1.0))
    sharp = float(_get_edit(edits, "adj_sharpness", 0.0) or 0.0)
    skin = np.zeros(out.shape[:2], np.float32) if sharp > 0 and skin_amount > 0 else None
    out = soften_faces(out, skin_amount, skin)
    if skin is not None:
        skin *= min(1.0, skin_amount * 2.0)

    auto = _get_edit(edits, "adj_auto", None)
    sh = float(_get_edit(edits, "adj_shadows", 0.0) or 0.0)
    ex = float(_get_edit(edits, "adj_exposure", 0.0) or 0.0)
    co = float(_get_edit(edits, "adj_contrast", 0.0) or 0.0)
    sa = float(_get_edit(edits, "adj_saturation", 0.0) or 0.0)
    te = float(_get_edit(edits, "adj_temperature", 0.0) or 0.0)
    need_color = (auto is True) or (auto is None and not is_v1) or any(abs(v) > 1e-4 for v in (sh, ex, co, sa, te))
    if not need_color:
        return np.ascontiguousarray(sharpen_image(out, sharp, skin)), fc, fb

    f = out.astype(np.float32) / 255.0
    if auto is True:  # auto-levels Shotwell 0.5..99.5% al 45% + CLAHE morbido
        f = _auto_levels(f, 0.5, 99.5, 0.45)
        f = _clahe_soft(f, 1.6, 0.5)
    elif auto is None and not is_v1:  # leggero polish non esasperato
        f = _auto_levels(f, 0.5, 99.5, 0.18)
        gray = (f @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None]
        f = np.clip(gray + (f - gray) * 1.05, 0.0, 1.0)
    f = apply_shadows_curve(f, float(np.clip(sh, -0.5, 1.0)))
    if abs(ex) > 1e-4:
        f = np.clip(f * (2.0 ** (0.8 * float(np.clip(ex, -1, 1)))), 0.0, 1.0)
    if abs(co) > 1e-4:
        f = np.clip((f - 0.5) * (1.0 + 0.6 * float(np.clip(co, -1, 1))) + 0.5, 0.0, 1.0)
    if abs(sa) > 1e-4:
        gray = (f @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None]
        f = np.clip(gray + (f - gray) * (1.0 + float(np.clip(sa, -1, 1))), 0.0, 1.0)
    if abs(te) > 1e-4:
        t = float(np.clip(te, -1, 1))
        f = np.clip(f * np.array([1.0 + 0.12 * t, 1.0 + 0.02 * t, 1.0 - 0.12 * t], dtype=np.float32), 0.0, 1.0)
    return np.ascontiguousarray(sharpen_image((f * 255.0 + 0.5).astype(np.uint8), sharp, skin)), fc, fb


def dhash_hex(img: np.ndarray) -> str:
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if img.ndim == 3 else img
    small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    v = 0
    for b in bits:
        v = (v << 1) | int(b)
    return f"{v:016x}"


def hamming_hex(a: str, b: str) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# =============================================================================
#  Metadati: EXIF foto, QuickTime/ffmpeg video, fuso orario GPS
# =============================================================================
_TZ_FINDER = None
_TZ_LOCK = threading.Lock()


def timezone_at(lat: float, lon: float) -> Optional[str]:
    global _TZ_FINDER
    try:
        with _TZ_LOCK:
            if _TZ_FINDER is None:
                from timezonefinder import TimezoneFinder
                _TZ_FINDER = TimezoneFinder()
            tz = _TZ_FINDER.timezone_at(lng=float(lon), lat=float(lat))
            if tz is None and hasattr(_TZ_FINDER, "closest_timezone_at"):
                tz = _TZ_FINDER.closest_timezone_at(lng=float(lon), lat=float(lat))
            return tz
    except Exception as e:
        LOG.debug("timezonefinder errore: %s", e)
        return None


def utc_to_local_at(utc_dt: _dt.datetime, lat: Optional[float], lon: Optional[float]) -> _dt.datetime:
    """Converte un datetime UTC (naive o aware) nell'orario locale delle coordinate (naive)."""
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=_dt.timezone.utc)
    tzname = timezone_at(lat, lon) if (lat is not None and lon is not None) else None
    if tzname and ZoneInfo is not None:
        try:
            return utc_dt.astimezone(ZoneInfo(tzname)).replace(tzinfo=None)
        except Exception:
            pass
    return utc_dt.astimezone().replace(tzinfo=None)  # fuso orario del sistema


def _rational(v: Any) -> float:
    try:
        if isinstance(v, tuple) and len(v) == 2:
            return float(v[0]) / float(v[1]) if float(v[1]) else 0.0
        return float(v)
    except Exception:
        return 0.0


def _dms_to_deg(dms: Any, ref: Any) -> Optional[float]:
    try:
        d, m, s = (_rational(x) for x in dms)
        val = d + m / 60.0 + s / 3600.0
        ref = ref.decode() if isinstance(ref, bytes) else str(ref or "")
        if ref.strip().upper() in ("S", "W"):
            val = -val
        return val
    except Exception:
        return None


def _parse_exif_dt(s: Any) -> Optional[_dt.datetime]:
    if not s:
        return None
    s = s.decode(errors="ignore") if isinstance(s, bytes) else str(s)
    s = s.strip().replace("\x00", "")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return _dt.datetime.strptime(s[:19] if "S" in fmt else s[:16], fmt)
        except ValueError:
            continue
    return None


def extract_photo_metadata(path: Path) -> Dict[str, Any]:
    """Estrae data/ora, offset, GPS (lat, lon, data/ora UTC) e dimensioni da una foto."""
    info: Dict[str, Any] = {"exif_dt": None, "offset": None, "lat": None, "lon": None, "gps_utc": None,
                            "width": 0, "height": 0, "device": "", "gps_accuracy": None}
    if path.suffix.lower() in RAW_EXTS:
        return extract_raw_metadata(path, info)
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            w, h = im.size
            orient = exif.get(274, 1) if exif else 1
            if orient in (5, 6, 7, 8):
                w, h = h, w
            info["width"], info["height"] = w, h
            if not exif:
                return info
            info["device"] = device_label(exif.get(271), exif.get(272))
            sub = {}
            try:
                sub = exif.get_ifd(0x8769) or {}
            except Exception:
                sub = {}
            dt_s = sub.get(36867) or sub.get(36868) or exif.get(36867) or exif.get(306)
            info["exif_dt"] = _parse_exif_dt(dt_s)
            off = sub.get(36881) or sub.get(36880)
            if off:
                info["offset"] = off.decode() if isinstance(off, bytes) else str(off)
            gps = {}
            try:
                gps = exif.get_ifd(0x8825) or {}
            except Exception:
                gps = {}
            if gps:
                lat = _dms_to_deg(gps.get(2), gps.get(1)) if gps.get(2) else None
                lon = _dms_to_deg(gps.get(4), gps.get(3)) if gps.get(4) else None
                if lat is not None and lon is not None and not (abs(lat) < 1e-9 and abs(lon) < 1e-9) \
                        and -90 <= lat <= 90 and -180 <= lon <= 180:
                    info["lat"], info["lon"] = round(lat, 7), round(lon, 7)
                if gps.get(31) is not None:  # GPSHPositioningError (metri)
                    try:
                        acc = _rational(gps.get(31))
                        if 0 < acc < 100000:
                            info["gps_accuracy"] = round(acc, 1)
                    except Exception:
                        pass
                ds, ts = gps.get(29), gps.get(7)
                if ds and ts:
                    try:
                        ds = ds.decode() if isinstance(ds, bytes) else str(ds)
                        hh, mm, ss = (_rational(x) for x in ts)
                        base = _dt.datetime.strptime(ds.strip()[:10].replace("-", ":"), "%Y:%m:%d")
                        info["gps_utc"] = base + _dt.timedelta(hours=hh, minutes=mm, seconds=int(ss))
                    except Exception:
                        pass
    except Exception as e:
        LOG.debug("EXIF non leggibile %s: %s", path, e)
    return info


def extract_raw_metadata(path: Path, info: Dict[str, Any]) -> Dict[str, Any]:
    """Metadati di una foto RAW: EXIF con exifread, dimensioni con rawpy."""
    if exifread is not None:
        try:
            with open(path, "rb") as fh:
                tags = exifread.process_file(fh, details=False)
            g = lambda k: tags.get(k).values if tags.get(k) is not None else None  # noqa: E731
            t = lambda k: str(tags.get(k)).strip() if tags.get(k) is not None else ""  # noqa: E731
            info["device"] = device_label(t("Image Make") or None, t("Image Model") or None)
            info["exif_dt"] = _parse_exif_dt(t("EXIF DateTimeOriginal") or t("EXIF DateTimeDigitized") or t("Image DateTime"))
            off = t("EXIF OffsetTimeOriginal") or t("EXIF OffsetTime")
            if off:
                info["offset"] = off
            lat_v, lon_v = g("GPS GPSLatitude"), g("GPS GPSLongitude")
            if lat_v and lon_v:
                lat = _dms_to_deg([float(x) for x in lat_v], t("GPS GPSLatitudeRef"))
                lon = _dms_to_deg([float(x) for x in lon_v], t("GPS GPSLongitudeRef"))
                if lat is not None and lon is not None and not (abs(lat) < 1e-9 and abs(lon) < 1e-9) \
                        and -90 <= lat <= 90 and -180 <= lon <= 180:
                    info["lat"], info["lon"] = round(lat, 7), round(lon, 7)
            ds, ts = t("GPS GPSDate"), g("GPS GPSTimeStamp")
            if ds and ts:
                try:
                    hh, mm, ss = (float(x) for x in ts)
                    base = _dt.datetime.strptime(ds[:10].replace("-", ":"), "%Y:%m:%d")
                    info["gps_utc"] = base + _dt.timedelta(hours=hh, minutes=mm, seconds=int(ss))
                except Exception:
                    pass
        except Exception as e:
            LOG.debug("EXIF RAW non leggibile %s: %s", path, e)
    if RAW_OK:
        try:
            with rawpy.imread(str(path)) as raw:
                w, h = int(raw.sizes.width), int(raw.sizes.height)
                if int(getattr(raw.sizes, "flip", 0) or 0) in (5, 6):
                    w, h = h, w
                info["width"], info["height"] = w, h
        except Exception as e:
            LOG.debug("RAW non leggibile %s: %s", path, e)
    return info


_RE_UTC_OFFSET = re.compile(r"^([+-])(\d{1,2}):?(\d{2})$")


def parse_utc_offset(v: Any) -> Optional[_dt.timedelta]:
    """Offset EXIF (OffsetTimeOriginal) come "+02:00", "-0530", "+2:00" -> timedelta; None se assente/non valido."""
    m = _RE_UTC_OFFSET.match(str(v or "").strip())
    if not m:
        return None
    off = _dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
    return -off if m.group(1) == "-" else off


def resolve_photo_timestamp(meta: Mapping[str, Any], path: Path) -> Tuple[_dt.datetime, str]:
    """Orario locale finale: EXIF, oppure GPS (UTC -> fuso delle coordinate) se manca/diverge > 120s.

    Se l'EXIF ha anche l'offset (OffsetTimeOriginal) ed EXIF-offset coincide con l'UTC del GPS, l'orario EXIF
    e' l'ora locale reale e vince (tolleranza 300 s): in mare il fuso delle coordinate e' quello nautico (Etc/GMT...), non l'ora
    della nave, e il GPS sposterebbe la foto di 1-2 ore."""
    exif_dt = meta.get("exif_dt")
    gps_local = None
    if meta.get("gps_utc") is not None:
        gps_local = utc_to_local_at(meta["gps_utc"], meta.get("lat"), meta.get("lon"))
    if exif_dt is not None and gps_local is not None:
        off = parse_utc_offset(meta.get("offset"))
        gps_utc = meta["gps_utc"].replace(tzinfo=None) if meta["gps_utc"].tzinfo is None \
            else meta["gps_utc"].astimezone(_dt.timezone.utc).replace(tzinfo=None)
        # 300 s: l'UTC del GPS e' quello dell'ultimo fix, che puo' avere qualche minuto
        if off is not None and abs(((exif_dt - off) - gps_utc).total_seconds()) <= 300:
            return exif_dt, "exif"
        if abs((exif_dt - gps_local).total_seconds()) > 120:
            return gps_local, "gps"
        return exif_dt, "exif"
    if exif_dt is not None:
        return exif_dt, "exif"
    if gps_local is not None:
        return gps_local, "gps"
    return _dt.datetime.fromtimestamp(path.stat().st_mtime), "file_mtime"


_RE_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_RE_ISO6709 = re.compile(r"([+-]\d{1,3}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)")
_RE_TAG = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*:\s*(.+?)\s*$")
_RE_VSTREAM = re.compile(r"Stream #\d+:\d+.*?: Video: .*?(\d{2,5})x(\d{2,5})")


def _parse_any_iso(s: str) -> Tuple[Optional[_dt.datetime], bool]:
    """Parsa date ISO con o senza offset. Ritorna (datetime, ha_offset_o_Z)."""
    s = s.strip()
    m = re.match(r"(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?", s)
    if not m:
        return None, False
    d = _dt.datetime(*(int(m.group(i)) for i in range(1, 7)))
    tz = m.group(7)
    if not tz:
        return d, False
    if tz == "Z":
        return d.replace(tzinfo=_dt.timezone.utc), True
    tz = tz.replace(":", "")
    sign = 1 if tz[0] == "+" else -1
    off = _dt.timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5]))
    return d.replace(tzinfo=_dt.timezone(sign * off)), True


def video_device_from_tags(tags: Mapping[str, str]) -> str:
    for mk, mo in (("com.apple.quicktime.make", "com.apple.quicktime.model"), ("com.android.manufacturer", "com.android.model"),
                   ("make", "model"), ("make-eng", "model-eng")):
        if tags.get(mk) or tags.get(mo):
            return device_label(tags.get(mk), tags.get(mo))
    return ""


def probe_video_metadata(path: Path) -> Dict[str, Any]:
    """Legge i metadati video con `ffmpeg -hide_banner -i`.

    Priorita' obbligatoria: com.apple.quicktime.creationdate > creation_time.
    """
    info: Dict[str, Any] = {"duration": 0.0, "lat": None, "lon": None, "local_dt": None, "source": "",
                            "has_audio": False, "width": 0, "height": 0, "rotation": 0, "device": "", "gps_accuracy": None}
    try:
        res = run_ffmpeg(["-i", str(path)], timeout=60)
        txt = res.stderr.decode("utf-8", errors="replace")
    except Exception as e:
        LOG.warning("ffmpeg probe fallito %s: %s", path, e)
        return info
    m = _RE_DURATION.search(txt)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    tags: Dict[str, str] = {}
    for line in txt.splitlines():
        tm = _RE_TAG.match(line)
        if tm:
            k = tm.group(1).lower()
            if k not in tags:
                tags[k] = tm.group(2)
        if "Audio:" in line and "Stream #" in line:
            info["has_audio"] = True
        vm = _RE_VSTREAM.search(line)
        if vm and not info["width"]:
            info["width"], info["height"] = int(vm.group(1)), int(vm.group(2))
        rm = re.search(r"rotation of (-?\d+(?:\.\d+)?) degrees", line)
        if rm:
            info["rotation"] = int(round(float(rm.group(1))))
    for key in ("com.apple.quicktime.location.iso6709", "location", "location-eng", "iso6709"):
        if key in tags:
            lm = _RE_ISO6709.search(tags[key])
            if lm:
                lat, lon = float(lm.group(1)), float(lm.group(2))
                if -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0):
                    info["lat"], info["lon"] = lat, lon
                    break
    info["device"] = video_device_from_tags(tags)
    acc = tags.get("com.apple.quicktime.location.accuracy.horizontal")
    if acc:
        try:
            info["gps_accuracy"] = round(float(acc), 1)
        except ValueError:
            pass
    # 1) com.apple.quicktime.creationdate (ora locale reale dello scatto, con offset)
    qt = tags.get("com.apple.quicktime.creationdate")
    if qt:
        d, has_tz = _parse_any_iso(qt)
        if d is not None:
            info["local_dt"] = d.replace(tzinfo=None)  # l'orario "da parete" e' gia' quello locale
            info["source"] = "quicktime_creationdate"
    # 2) creation_time (UTC, spesso alterato da esportazioni / AirDrop)
    if info["local_dt"] is None and "creation_time" in tags:
        d, has_tz = _parse_any_iso(tags["creation_time"])
        if d is not None and d.year > 1971:
            if d.tzinfo is None:
                d = d.replace(tzinfo=_dt.timezone.utc)
            info["local_dt"] = utc_to_local_at(d, info["lat"], info["lon"])
            info["source"] = "creation_time"
    if info["local_dt"] is None:
        info["local_dt"] = _dt.datetime.fromtimestamp(path.stat().st_mtime)
        info["source"] = "file_mtime"
    if abs(info["rotation"]) in (90, 270) and info["width"]:
        info["width"], info["height"] = info["height"], info["width"]
    return info


# =============================================================================
#  Coerenza spazio-temporale (gemelli e "teletrasporti")
# =============================================================================
def validate_and_fix_spatiotemporal_coherency(entries: List[TimelineEntry], fix: bool = True,
                                              twin_tol_s: float = 300.0, jump_km: float = 30.0,
                                              pingpong_h: float = 8.0, max_kmh: float = 900.0,
                                              name_match: str = "strict") -> List[TimelineEntry]:
    """Corregge incoerenze tra orari e posizioni.

    1. Foto e video gemelli (stesso prefisso, es. Live Photo) che discordano > 300s vengono allineati
       nella stessa posizione temporale (il video prende l'orario della foto, piu' affidabile).
       Il solo nome non basta: vedi name_twin_match (stessa cartella, stesso dispositivo, GPS/orari compatibili).
    2. "Teletrasporti" / ping-pong A -> B -> A (> 30 km entro 8h) o velocita' implicita > 900 km/h:
       il timestamp dell'elemento anomalo viene riancorato alla mediana del cluster GPS compatibile
       nel resto del viaggio. Con fix=False si emette solo un avviso e si scrive una nota.
    """
    media = [e for e in entries if e.kind in ("photo", "video") and e.dt is not None]
    # --- 1. gemelli foto/video ---------------------------------------------
    by_prefix: Dict[str, List[TimelineEntry]] = defaultdict(list)
    for e in media:
        by_prefix[e.prefix or file_prefix(e.path)].append(e)
    for pref, group in by_prefix.items():
        photos = [e for e in group if e.kind == "photo"]
        videos = [e for e in group if e.kind == "video"]
        if not photos or not videos:
            continue
        for v in videos:
            if v.timestamp_manual:
                continue  # orario impostato a mano dall'utente: non toccarlo
            matches = [p for p in photos if name_twin_match(p, v, name_match, twin_tol_s)[0]]
            if not matches:
                if len(group) > 1 and name_match != "off":
                    LOG.debug("Nome simile ma non gemelli: %s (%s)", Path(v.path).name,
                              name_twin_match(photos[0], v, name_match, twin_tol_s)[1])
                continue
            ref = sorted(matches, key=lambda e: (same_device(e, v) is not True, e.timestamp_source != "gps",
                                                 e.timestamp_source == "file_mtime"))[0]
            delta = abs((v.dt - ref.dt).total_seconds())
            if delta > twin_tol_s:
                msg = f"Orario allineato al gemello {Path(ref.path).name} (scarto {delta / 60:.0f} min)"
                if fix:
                    v.align_dt(ref.dt, "twin")
                    if ref.timestamp_orig and v.timestamp_orig and not ref.timestamp_manual and time_device_key(ref) == time_device_key(v):
                        v.timestamp_orig = ref.timestamp_orig  # stesso originale: seguono insieme ogni correzione
                    if not v.has_gps and ref.has_gps:
                        v.lat, v.lon = ref.lat, ref.lon
                        v.gps_accuracy_m = ref.gps_accuracy_m
                        v.location_source = "gemello"
                    v.add_note(msg)
                else:
                    v.add_note("⚠ " + msg.replace("allineato", "da allineare"))
                LOG.info("Gemelli %s: %s", pref, msg)
    # --- 2. teletrasporti -----------------------------------------------------
    gps = sorted([e for e in media if e.has_gps], key=lambda e: e.dt)
    if len(gps) < 3:
        return entries
    anomalies: List[TimelineEntry] = []
    for i in range(1, len(gps) - 1):
        a, b, c = gps[i - 1], gps[i], gps[i + 1]
        d_ab = haversine_km(a.lat, a.lon, b.lat, b.lon)
        d_bc = haversine_km(b.lat, b.lon, c.lat, c.lon)
        d_ac = haversine_km(a.lat, a.lon, c.lat, c.lon)
        span_h = (c.dt - a.dt).total_seconds() / 3600.0
        pingpong = d_ab > jump_km and d_bc > jump_km and d_ac < jump_km and span_h < pingpong_h
        dt_ab = max(1.0, (b.dt - a.dt).total_seconds()) / 3600.0
        dt_bc = max(1.0, (c.dt - b.dt).total_seconds()) / 3600.0
        too_fast = (d_ab / dt_ab > max_kmh and d_ab > jump_km) and (d_bc / dt_bc > max_kmh and d_bc > jump_km)
        if (pingpong or too_fast) and not b.timestamp_manual:
            anomalies.append(b)
    for b in anomalies:
        others = [e for e in gps if e is not b and e not in anomalies
                  and haversine_km(e.lat, e.lon, b.lat, b.lon) <= jump_km]
        what = "teletrasporto/ping-pong"
        if not others:
            b.add_note(f"⚠ Possibile {what}: nessun cluster GPS compatibile, orario invariato")
            LOG.warning("Anomalia %s su %s: nessun cluster compatibile", what, Path(b.path).name)
            continue
        ts = sorted(e.dt.timestamp() for e in others)
        med = _dt.datetime.fromtimestamp(float(np.median(ts)))
        old = b.dt
        if fix:
            b.align_dt(med, "reanchored")
            b.add_note(f"Orario corretto ({what}): {old:%d/%m %H:%M} → {med:%d/%m %H:%M}")
            LOG.info("Anomalia %s su %s: %s -> %s", what, Path(b.path).name, old, med)
        else:
            b.add_note(f"⚠ Possibile {what} ({old:%d/%m %H:%M}), non corretto (--no-fix-anomalies)")
            LOG.warning("Anomalia %s su %s non corretta (--no-fix-anomalies)", what, Path(b.path).name)
    return entries


# =============================================================================
#  Cache persistente SQLite della scansione
# =============================================================================
class ScanCache:
    """Cache (path, mtime, size, parametri) -> risultato dell'analisi in JSON."""

    def __init__(self, path: Path = SCAN_CACHE_FILE):
        self.path = path
        self.lock = threading.Lock()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(path), check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS scan (path TEXT, mtime REAL, size INTEGER, params TEXT, "
                            "data TEXT, PRIMARY KEY(path, params))")
            self.db.commit()
        except Exception as e:
            LOG.warning("Cache SQLite non disponibile (%s): %s", path, e)
            self.db = None

    def get(self, p: Path, params: str) -> Optional[Dict[str, Any]]:
        if self.db is None:
            return None
        try:
            st = p.stat()
            with self.lock:
                row = self.db.execute("SELECT mtime, size, data FROM scan WHERE path=? AND params=?",
                                      (str(p.resolve()), params)).fetchone()
            if row and abs(row[0] - st.st_mtime) < 1e-3 and row[1] == st.st_size:
                return json.loads(row[2])
        except Exception:
            return None
        return None

    def put(self, p: Path, params: str, data: Mapping[str, Any]) -> None:
        if self.db is None:
            return
        try:
            st = p.stat()
            with self.lock:
                self.db.execute("INSERT OR REPLACE INTO scan VALUES (?,?,?,?,?)",
                                (str(p.resolve()), st.st_mtime, st.st_size, params, json.dumps(data, default=str)))
                self.db.commit()
        except Exception as e:
            LOG.debug("Cache put fallita: %s", e)

    def latest(self, path: str) -> Optional[Tuple[float, int, Dict[str, Any]]]:
        """Ultima analisi salvata per quel percorso, con qualunque parametro: (mtime, size, dati). Il file puo' non esistere piu'."""
        if self.db is None:
            return None
        try:
            with self.lock:
                row = self.db.execute("SELECT mtime, size, data FROM scan WHERE path=? ORDER BY rowid DESC LIMIT 1", (str(path),)).fetchone()
            return (row[0], row[1], json.loads(row[2])) if row else None
        except Exception:
            return None

    def copy_path(self, old: str, new: Path) -> None:
        """File rinominato: le analisi gia' fatte valgono anche per il nuovo nome."""
        if self.db is None:
            return
        try:
            with self.lock:
                rows = self.db.execute("SELECT mtime, size, params, data FROM scan WHERE path=?", (str(old),)).fetchall()
            st = new.stat()
            for mtime, size, params, raw in rows:
                if size == st.st_size and abs(mtime - st.st_mtime) < 1e-3:
                    self.put(new, params, {**json.loads(raw), **_name_fields(new)})
        except Exception as e:
            LOG.debug("Cache copy fallita: %s", e)

    def close(self) -> None:
        if self.db is not None:
            self.db.close()


def scan_media_dir(media_dir: Path, recursive: bool = True, include_raw: bool = False) -> Tuple[List[Path], List[Path]]:
    """Scansione della cartella media (con le sottocartelle se recursive) ignorando file e cartelle nascosti.
    Le foto RAW sono escluse salvo include_raw; anche allora un RAW con accanto lo stesso scatto in JPEG/HEIC
    (stesso nome, stessa cartella) viene saltato per non avere doppioni."""
    photos, videos, raws = [], [], []
    for p in sorted(media_dir.rglob("*") if recursive else media_dir.iterdir()):
        try:
            rel = p.relative_to(media_dir)
        except ValueError:
            rel = p
        if any(part.startswith(".") or part.startswith("._") for part in rel.parts):
            continue
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in PHOTO_EXTS:
            photos.append(p)
        elif ext in VIDEO_EXTS:
            videos.append(p)
        elif ext in RAW_EXTS:
            raws.append(p)
    if raws:
        if not include_raw:
            LOG.info("Ignorate %d foto RAW (usa --include-raw per caricarle)", len(raws))
        elif not RAW_OK:
            LOG.warning("Ignorate %d foto RAW: manca rawpy (rilancia setup_venv.sh)", len(raws))
        else:
            have = {(q.parent, q.stem.lower()) for q in photos}
            keep = [r for r in raws if (r.parent, r.stem.lower()) not in have]
            if len(keep) < len(raws):
                LOG.info("Saltate %d foto RAW che hanno gia' il JPEG/HEIC", len(raws) - len(keep))
            photos = sorted(photos + keep)
    return photos, videos


# =============================================================================
#  Geolocalizzazione ibrida in italiano (GeoNames locale + POI + mari)
# =============================================================================
GEONAMES_BASE = "https://download.geonames.org/export/dump/"
NATURAL_EARTH_BASE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
NATURAL_EARTH_MIRRORS = [NATURAL_EARTH_BASE, "https://cdn.jsdelivr.net/gh/nvkelso/natural-earth-vector@master/geojson/"]

MARINE_IT = {
    "Mediterranean Sea": "Mar Mediterraneo", "Tyrrhenian Sea": "Mar Tirreno", "Adriatic Sea": "Mar Adriatico",
    "Ionian Sea": "Mar Ionio", "Ligurian Sea": "Mar Ligure", "Sea of Sardinia": "Mare di Sardegna",
    "Balearic Sea": "Mar delle Baleari", "Gulf of Lion": "Golfo del Leone", "Golfe du Lion": "Golfo del Leone",
    "Aegean Sea": "Mar Egeo", "Sea of Crete": "Mar di Creta", "Alboran Sea": "Mare di Alboran",
    "Strait of Gibraltar": "Stretto di Gibilterra", "Strait of Messina": "Stretto di Messina",
    "Gulf of Naples": "Golfo di Napoli", "Gulf of Taranto": "Golfo di Taranto", "Gulf of Venice": "Golfo di Venezia",
    "Gulf of Trieste": "Golfo di Trieste", "Gulf of Genoa": "Golfo di Genova", "Bay of Biscay": "Golfo di Biscaglia",
    "North Sea": "Mare del Nord", "Baltic Sea": "Mar Baltico", "English Channel": "Canale della Manica",
    "Atlantic Ocean": "Oceano Atlantico", "North Atlantic Ocean": "Oceano Atlantico settentrionale",
    "South Atlantic Ocean": "Oceano Atlantico meridionale", "Pacific Ocean": "Oceano Pacifico",
    "North Pacific Ocean": "Oceano Pacifico settentrionale", "South Pacific Ocean": "Oceano Pacifico meridionale",
    "Indian Ocean": "Oceano Indiano", "Arctic Ocean": "Oceano Artico", "Southern Ocean": "Oceano Antartico",
    "Red Sea": "Mar Rosso", "Black Sea": "Mar Nero", "Caspian Sea": "Mar Caspio", "Caribbean Sea": "Mar dei Caraibi",
    "Gulf of Mexico": "Golfo del Messico", "Persian Gulf": "Golfo Persico", "Arabian Sea": "Mar Arabico",
    "Bay of Bengal": "Golfo del Bengala", "South China Sea": "Mar Cinese Meridionale",
    "East China Sea": "Mar Cinese Orientale", "Sea of Japan": "Mar del Giappone", "Coral Sea": "Mar dei Coralli",
    "Tasman Sea": "Mar di Tasmania", "Norwegian Sea": "Mare di Norvegia", "Celtic Sea": "Mar Celtico",
    "Irish Sea": "Mare d'Irlanda", "Sea of Marmara": "Mar di Marmara", "Levantine Sea": "Mar di Levante",
    "Gulf of Aden": "Golfo di Aden", "Gulf of Thailand": "Golfo di Thailandia", "Andaman Sea": "Mare delle Andamane",
    "Java Sea": "Mar di Giava", "Philippine Sea": "Mar delle Filippine", "Bering Sea": "Mare di Bering",
    "Gulf of Bothnia": "Golfo di Botnia", "Gulf of Finland": "Golfo di Finlandia", "Kattegat": "Kattegat",
    "Skagerrak": "Skagerrak", "Strait of Bonifacio": "Bocche di Bonifacio", "Gulf of Cadiz": "Golfo di Cadice",
    "Gulf of Corinth": "Golfo di Corinto", "Libyan Sea": "Mar Libico", "Gulf of Sidra": "Golfo della Sirte",
    "Gulf of Gabes": "Golfo di Gabès", "Gulf of Valencia": "Golfo di Valencia", "Bay of Naples": "Golfo di Napoli",
}
_MARINE_WORDS = [("Sea of ", "Mare di "), ("Gulf of ", "Golfo di "), ("Bay of ", "Baia di "), ("Strait of ", "Stretto di "),
                 (" Sea", ""), (" Ocean", ""), (" Gulf", ""), (" Bay", ""), (" Strait", "")]


def translate_marine_name(name: str, name_it: Optional[str] = None) -> str:
    if name_it:
        return name_it
    if name in MARINE_IT:
        return MARINE_IT[name]
    for en, it in _MARINE_WORDS[:4]:
        if name.startswith(en):
            return it + name[len(en):]
    if name.endswith(" Sea"):
        return "Mar " + name[:-4]
    if name.endswith(" Ocean"):
        return "Oceano " + name[:-6]
    if name.endswith(" Gulf"):
        return "Golfo " + name[:-5]
    if name.endswith(" Bay"):
        return "Baia " + name[:-4]
    return name


def point_in_polygon(lon: float, lat: float, ring: np.ndarray) -> bool:
    """Ray casting (anello Nx2 lon/lat)."""
    x, y = ring[:, 0], ring[:, 1]
    x2, y2 = np.roll(x, -1), np.roll(y, -1)
    cond = ((y > lat) != (y2 > lat))
    with np.errstate(divide="ignore", invalid="ignore"):
        xint = (x2 - x) * (lat - y) / (y2 - y) + x
    return bool(np.count_nonzero(cond & (lon < xint)) % 2)


def geometry_polygons(geom: Mapping[str, Any]) -> List[List[np.ndarray]]:
    """Polygon/MultiPolygon GeoJSON -> lista di poligoni (lista di anelli numpy)."""
    if not geom:
        return []
    t = geom.get("type")
    coords = geom.get("coordinates") or []
    polys = []
    if t == "Polygon":
        polys = [coords]
    elif t == "MultiPolygon":
        polys = coords
    out = []
    for poly in polys:
        rings = [np.asarray(r, dtype=np.float64)[:, :2] for r in poly if len(r) >= 3]
        if rings:
            out.append(rings)
    return out


class LocalItalianGeoDB:
    """Database geografico locale in italiano, in stile Immich.

    - cities500 + alternateNamesV2 (GeoNames) filtrati sui nomi italiani in SQLite (geonames_it.sqlite)
    - cKDTree su sfera 3D per il reverse geocoding offline
    - Paesi tradotti con babel; POI turistici da Nominatim (cache permanente ~250m) o dump GeoNames per Paese
    - mari/oceani da Natural Earth (ne_10m_geography_marine_polys)
    """

    POI_CELL_DEG = 0.00225  # ~250 m (vecchia cache POI, non piu' usata per le nuove query)
    REV_CELL_DEG = 0.0004  # ~45 m: cella della cache del reverse geocoding Nominatim
    POI_MAX_ACC_M = 100.0  # oltre questa imprecisione GPS non si attribuisce un POI
    DISTRICT_MAX_ACC_M = 300.0  # oltre questa non si attribuisce il quartiere
    NON_CITY_FCODES = {"PPLX", "PPLH", "PPLQ", "PPLW", "PPLCH"}  # sezioni, storici, abbandonati

    def __init__(self, cache_dir: Path = CACHE_ROOT, offline: bool = False, auto_download: bool = True):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.offline = offline
        self.auto_download = auto_download
        self.db_path = self.cache_dir / "geonames_it.sqlite"
        self.poi_cache_path = self.cache_dir / "osm_poi_cache.sqlite"
        self.tree = None
        self.ids: Optional[np.ndarray] = None
        self.rows: Dict[int, Tuple] = {}
        self.pop: Optional[np.ndarray] = None
        self._countries: Dict[str, str] = {}
        self._marine: Optional[List[Tuple[str, Tuple[float, float, float, float], List[List[np.ndarray]]]]] = None
        self._poi_trees: Dict[str, Any] = {}
        self._last_osm = 0.0
        self._lock = threading.Lock()
        self._osm_fail = 0
        self._build_failed = False
        self.ready = False
        self._init_countries()
        self._init_poi_cache()

    # ---- Paesi in italiano --------------------------------------------------
    def _init_countries(self) -> None:
        try:
            from babel import Locale
            self._countries = dict(Locale.parse("it").territories)
        except Exception as e:
            LOG.debug("babel non disponibile: %s", e)
            self._countries = {}

    def country_it(self, cc: str) -> str:
        if not cc:
            return ""
        return self._countries.get(cc.upper(), cc.upper())

    # ---- costruzione DB GeoNames ---------------------------------------------
    def ensure_loaded(self) -> bool:
        if self.ready:
            return True
        if self._build_failed:
            return False
        with self._lock:
            if self.ready or self._build_failed:
                return self.ready
            if not self._db_valid():
                if self.offline or not self.auto_download:
                    LOG.warning("DB GeoNames assente (offline o download disattivato): etichette per coordinate")
                    self._build_failed = True
                    return False
                try:
                    built = self._build_geonames_db()
                except Exception as e:
                    LOG.warning("Costruzione DB GeoNames fallita: %s", e)
                    built = False
                if not built:
                    LOG.warning("DB GeoNames non disponibile: etichette per coordinate (riprovera' al prossimo avvio)")
                    self._build_failed = True
                    return False
            try:
                self._load_tree()
                self.ready = True
            except Exception as e:
                LOG.warning("DB GeoNames non caricabile: %s", e)
                self._build_failed = True
                return False
        return True

    def _db_valid(self) -> bool:
        if not self.db_path.exists():
            return False
        try:
            db = sqlite3.connect(str(self.db_path))
            n = db.execute("SELECT COUNT(*) FROM places").fetchone()[0]
            db.close()
            return n > 0
        except Exception:
            return False

    def _build_geonames_db(self) -> bool:
        tmpdir = self.cache_dir / "_geonames_tmp"
        tmpdir.mkdir(exist_ok=True)
        cities_zip = tmpdir / "cities500.zip"
        alt_zip = tmpdir / "alternateNamesV2.zip"
        LOG.info("Primo avvio: preparo il database GeoNames in italiano (download ~200 MB, una sola volta)")
        if not download_file([GEONAMES_BASE + "cities500.zip"], cities_zip, min_bytes=100000, timeout=120):
            return False
        tmp_db = self.db_path.with_suffix(".building")
        if tmp_db.exists():
            tmp_db.unlink()
        db = sqlite3.connect(str(tmp_db))
        db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, "
                   "fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
        db.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        ids = set()
        with zipfile.ZipFile(cities_zip) as zf:
            name = [n for n in zf.namelist() if n.endswith(".txt")][0]
            with zf.open(name) as f:
                batch = []
                for raw in io.TextIOWrapper(f, encoding="utf-8"):
                    c = raw.rstrip("\n").split("\t")
                    if len(c) < 15:
                        continue
                    gid = int(c[0])
                    ids.add(gid)
                    batch.append((gid, c[1], None, float(c[4]), float(c[5]), c[7], c[8], c[10], int(c[14] or 0)))
                    if len(batch) >= 20000:
                        db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)", batch)
                        batch.clear()
                db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)", batch)
        db.commit()
        # nomi alternativi italiani (streaming, preferendo isPreferredName, escludendo colloquiali/storici)
        if download_file([GEONAMES_BASE + "alternateNamesV2.zip"], alt_zip, min_bytes=1000000, timeout=600):
            best: Dict[int, Tuple[int, str]] = {}
            with zipfile.ZipFile(alt_zip) as zf:
                name = [n for n in zf.namelist() if n.startswith("alternateNamesV2") and n.endswith(".txt")][0]
                with zf.open(name) as f:
                    for raw in io.TextIOWrapper(f, encoding="utf-8"):
                        if "\tit\t" not in raw:
                            continue
                        c = raw.rstrip("\n").split("\t")
                        if len(c) < 8 or c[2] != "it":
                            continue
                        gid = int(c[1])
                        if gid not in ids:
                            continue
                        if c[6] == "1" or c[7] == "1":  # isColloquial / isHistoric
                            continue
                        rank = (2 if c[4] == "1" else 0) + (0 if c[5] == "1" else 1)
                        prev = best.get(gid)
                        if prev is None or rank > prev[0]:
                            best[gid] = (rank, c[3])
            db.executemany("UPDATE places SET name_it=? WHERE id=?", [(v[1], k) for k, v in best.items()])
            db.commit()
            LOG.info("Nomi italiani GeoNames: %d", len(best))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('built', ?)", (dt_to_iso(_dt.datetime.now()),))
        db.commit()
        db.close()
        os.replace(tmp_db, self.db_path)
        for z in (cities_zip, alt_zip):  # elimina gli .zip
            try:
                z.unlink()
            except OSError:
                pass
        try:
            tmpdir.rmdir()
        except OSError:
            pass
        return True

    def _load_tree(self) -> None:
        from scipy.spatial import cKDTree
        db = sqlite3.connect(str(self.db_path))
        rows = db.execute("SELECT id, COALESCE(name_it, name), lat, lon, fcode, cc, pop, name FROM places").fetchall()
        db.close()
        arr = np.array([(r[2], r[3]) for r in rows], dtype=np.float64)
        self.tree = cKDTree(latlon_to_xyz(arr[:, 0], arr[:, 1]))
        self.ids = np.array([r[0] for r in rows], dtype=np.int64)
        self.pop = np.array([r[6] or 0 for r in rows], dtype=np.int64)
        self.rows = {i: r for i, r in enumerate(rows)}
        LOG.info("GeoNames: %d localita' indicizzate", len(rows))

    # ---- reverse geocoding ---------------------------------------------------
    def _neighbours(self, lat: float, lon: float, k: int = 24) -> List[Tuple[int, float]]:
        xyz = latlon_to_xyz(lat, lon)
        dists, idxs = self.tree.query(xyz, k=min(k, len(self.rows)))
        return [(int(i), chord_to_km(float(d))) for d, i in zip(np.atleast_1d(dists), np.atleast_1d(idxs))]

    def nearest_city(self, lat: float, lon: float) -> Optional[Dict[str, Any]]:
        """Comune/localita' per il punto: esclude le sezioni di citta' (PPLX) e i luoghi storici, poi sceglie
        con un punteggio popolazione/distanza (log10(pop) - 1.5 punti per km) tra le localita' entro 2 km dalla piu'
        vicina. Cosi' una frazione a 300 m vince su una citta' a 1.5 km, ma il centroide di una grande citta' a
        600 m vince su un quartiere periferico registrato come localita' autonoma."""
        if not self.ensure_loaded() or self.tree is None:
            return None
        neigh = self._neighbours(lat, lon)
        cands = [(i, d) for i, d in neigh if self.rows[i][4] not in self.NON_CITY_FCODES] or neigh
        d0 = cands[0][1]
        cands = [(i, d) for i, d in cands if d < d0 + 2.0]
        best_i, best_d = max(cands, key=lambda c: (math.log10(float(self.pop[c[0]]) + 10.0) - 1.5 * c[1], -c[1]))
        r = self.rows[best_i]
        return {"id": r[0], "name": r[1], "lat": r[2], "lon": r[3], "fcode": r[4], "cc": r[5], "pop": r[6],
                "dist_km": best_d, "country": self.country_it(r[5]), "name_orig": r[7] if len(r) > 7 else r[1]}

    def nearest_district(self, lat: float, lon: float, max_km: float = 1.2) -> Optional[str]:
        """Quartiere GeoNames (PPLX = sezione di localita') piu' vicino entro max_km: fallback offline."""
        if not self.ensure_loaded() or self.tree is None:
            return None
        for i, d in self._neighbours(lat, lon):
            if d > max_km:
                break
            if self.rows[i][4] == "PPLX":
                return self.rows[i][1]
        return None

    def cities_in_bbox(self, lat0: float, lon0: float, lat1: float, lon1: float, limit: int = 10) -> List[Dict[str, Any]]:
        if not self.ensure_loaded():
            return []
        try:
            db = sqlite3.connect(str(self.db_path))
            rows = db.execute("SELECT COALESCE(name_it, name), lat, lon, pop FROM places WHERE lat BETWEEN ? AND ? "
                              "AND lon BETWEEN ? AND ? AND fcode IN ('PPLC','PPLA','PPLA2','PPL','PPLA3') "
                              "ORDER BY pop DESC LIMIT ?", (lat0, lat1, lon0, lon1, limit)).fetchall()
            db.close()
            return [{"name": r[0], "lat": r[1], "lon": r[2], "pop": r[3]} for r in rows]
        except Exception:
            return []

    # ---- POI turistici: Nominatim con cache permanente + fallback GeoNames ---
    def _init_poi_cache(self) -> None:
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            db.execute("CREATE TABLE IF NOT EXISTS osm (cell TEXT PRIMARY KEY, name TEXT, kind TEXT, city TEXT, ts TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS gn_poi (id INTEGER PRIMARY KEY, cc TEXT, name TEXT, lat REAL, lon REAL, fcode TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS gn_done (cc TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS osm_rev (cell TEXT PRIMARY KEY, data TEXT, ts TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS it_names (k TEXT PRIMARY KEY, name TEXT, ts TEXT)")
            db.commit()
            db.close()
        except Exception as e:
            LOG.debug("cache POI non disponibile: %s", e)

    def _cell(self, lat: float, lon: float) -> str:
        dlon = self.POI_CELL_DEG / max(0.2, math.cos(math.radians(lat)))
        return f"{round(lat / self.POI_CELL_DEG)}:{round(lon / dlon)}"

    def _rev_cell(self, lat: float, lon: float) -> str:
        dlon = self.REV_CELL_DEG / max(0.2, math.cos(math.radians(lat)))
        return f"{round(lat / self.REV_CELL_DEG)}:{round(lon / dlon)}"

    def osm_reverse(self, lat: float, lon: float) -> Optional[Dict[str, Any]]:
        """Reverse geocoding Nominatim (confini amministrativi reali OSM, non il punto GeoNames piu' vicino).

        Ritorna {poi, district, subdivision, city, country, cc} oppure None (offline / errore).
        Cache permanente su celle di ~45 m; rate limit 1 richiesta/s come da policy Nominatim.
        """
        cell = self._rev_cell(lat, lon)
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            row = db.execute("SELECT data FROM osm_rev WHERE cell=?", (cell,)).fetchone()
            db.close()
            if row is not None:
                cached = json.loads(row[0]) if row[0] else None
                # risposte salvate da versioni precedenti con nomi in alfabeti non latini (es. amarico):
                # si richiedono di nuovo a Nominatim; offline si tengono solo i campi in caratteri latini
                # ... e quelle con un POI salvate prima della v5.14.1, che potevano avere il nome inglese
                # ("Priamar Fortress" invece di "Fortezza del Priamar")
                stale = bool(cached) and (_has_non_latin_fields(cached)
                                          or (cached.get("poi") and cached.get("v", 1) < OSM_REV_VERSION))
                if not cached or self.offline or not stale:
                    return _latin_only_fields(cached) if cached else None
        except Exception:
            pass
        if self.offline:
            return None
        # prima solo in italiano: dove manca name:it Nominatim usa il nome locale (in Italia e' italiano);
        # l'inglese solo se il nome locale non e' in caratteri latini (amarico, greco, cirillico...)
        data = self._nominatim_reverse(lat, lon, zoom=18, extratags=1, langs="it")
        if data is None:
            return None
        if _raw_has_non_latin(data):
            data = self._nominatim_reverse(lat, lon, zoom=18, extratags=1) or data
        parsed = parse_nominatim_reverse(data, lat, lon) if isinstance(data, dict) and not data.get("error") else None
        if parsed:
            parsed["v"] = OSM_REV_VERSION
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            db.execute("INSERT OR REPLACE INTO osm_rev VALUES (?,?,?)",
                       (cell, json.dumps(parsed, ensure_ascii=False) if parsed else "", dt_to_iso(_dt.datetime.now())))
            db.commit()
            db.close()
        except Exception:
            pass
        return parsed

    def _remote_json(self, url: str, timeout: float = 12.0, langs: Optional[str] = None) -> Optional[Any]:
        """GET JSON con rate limit 1 richiesta/s (policy Nominatim) e pausa di 2 minuti dopo 3 errori consecutivi."""
        if self.offline:
            return None
        if self._osm_fail >= 3:
            if time.time() - self._last_osm < 120.0:
                return None
            self._osm_fail = 2
        with self._lock:
            wait = 1.05 - (time.time() - self._last_osm)
            if wait > 0:
                time.sleep(wait)
            self._last_osm = time.time()
        try:
            data = json.loads(http_get(url, timeout=timeout, headers={"Accept-Language": langs or NOMINATIM_LANGS}).decode("utf-8"))
            self._osm_fail = 0
            return data
        except Exception as e:
            self._osm_fail += 1
            LOG.debug("servizio di geocoding non raggiungibile (%s): %s", url.split("?")[0], e)
            return None

    def _nominatim_reverse(self, lat: float, lon: float, zoom: int = 18, extratags: int = 0,
                           langs: Optional[str] = None) -> Optional[Dict[str, Any]]:
        langs = langs or NOMINATIM_LANGS
        params = {"format": "jsonv2", "lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "zoom": zoom,
                  "accept-language": langs, "namedetails": 1, "addressdetails": 1}
        if extratags:
            params["extratags"] = 1
        data = self._remote_json("https://nominatim.openstreetmap.org/reverse?" + urllib.parse.urlencode(params),
                                 langs=langs)
        return data if isinstance(data, dict) else None

    # ---- traduzione italiana dei nomi (GeoNames, OSM name:it, Wikidata) -----
    def _it_cache_get(self, key: str) -> Optional[str]:
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            row = db.execute("SELECT name FROM it_names WHERE k=?", (key,)).fetchone()
            db.close()
            return None if row is None else (row[0] or "")
        except Exception:
            return None

    def _it_cache_put(self, key: str, name: str) -> None:
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            db.execute("INSERT OR REPLACE INTO it_names VALUES (?,?,?)", (key, name or "", dt_to_iso(_dt.datetime.now())))
            db.commit()
            db.close()
        except Exception:
            pass

    def wikidata_label_it(self, qid: str) -> str:
        """Etichetta italiana dell'elemento Wikidata (cache permanente). "" se non c'e' o se non e' in caratteri latini."""
        qid = (qid or "").strip().split(";")[0].strip()
        if not re.fullmatch(r"Q\d+", qid):
            return ""
        key = f"wd:{qid}"
        hit = self._it_cache_get(key)
        if hit is not None:
            return hit
        data = self._remote_json("https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode(
            {"action": "wbgetentities", "ids": qid, "props": "labels", "languages": "it", "format": "json"}))
        if not isinstance(data, dict) or "entities" not in data:
            return ""  # errore di rete: non si salva, si riprovera'
        lab = ((((data.get("entities") or {}).get(qid) or {}).get("labels") or {}).get("it") or {}).get("value") or ""
        lab = lab.strip() if _is_latin(lab) else ""
        self._it_cache_put(key, lab)
        return lab

    def wikidata_qid_for_geonames(self, gid: Any) -> str:
        """Elemento Wikidata con quell'ID GeoNames (proprieta' P1566), cache permanente. "" se non trovato."""
        try:
            gid = int(gid)
        except (TypeError, ValueError):
            return ""
        key = f"gnwd:{gid}"
        hit = self._it_cache_get(key)
        if hit is not None:
            return hit
        data = self._remote_json("https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode(
            {"action": "query", "list": "search", "srsearch": f"haswbstatement:P1566={gid}", "srlimit": 1,
             "format": "json"}))
        if not isinstance(data, dict) or "query" not in data:
            return ""
        res = (data.get("query") or {}).get("search") or []
        qid = str(res[0].get("title") or "") if res else ""
        qid = qid if re.fullmatch(r"Q\d+", qid) else ""
        self._it_cache_put(key, qid)
        return qid

    def italian_city_name(self, name: str, cc: str, lat: float, lon: float,
                          gn_city: Optional[Mapping[str, Any]] = None) -> str:
        """Nome italiano del comune restituito da OSM (che, senza name:it, risponde in inglese o nel nome locale).

        1. GeoNames (offline): se il nome OSM coincide con il nome internazionale della localita' vicina -> name_it
        2. OSM: l'oggetto citta' (reverse zoom 10/13) con lo stesso nome -> il suo name:it
        3. Wikidata: etichetta italiana dell'elemento collegato a quell'oggetto OSM
        Risultati (anche negativi) in cache permanente."""
        if not name:
            return name
        if (gn_city is not None and gn_city.get("dist_km", 99.0) < 30.0 and _is_latin(gn_city.get("name"))
                and gn_city.get("name_orig") and gn_city["name"] != gn_city["name_orig"]):  # GeoNames ha name_it
            if _same_name(name, gn_city["name_orig"]):
                return gn_city["name"]
            if _same_name(name, gn_city["name"]):
                return name  # gia' il nome italiano
        if (cc or "").upper() == "IT":
            return name  # in Italia il nome OSM e' gia' quello italiano
        key = f"city:{(cc or '').upper()}:{_fold_name(name)}"
        hit = self._it_cache_get(key)
        if hit is not None:
            return hit or name
        if self.offline:
            return name
        found, answered = "", False
        for zoom in (10, 13):
            data = self._nominatim_reverse(lat, lon, zoom=zoom, extratags=1)
            if data is None:
                continue
            answered = True
            nd = data.get("namedetails") or {}
            names = {_fold_name(str(v)) for v in list(nd.values()) + [data.get("name") or ""] if v}
            if _fold_name(name) not in names:
                continue
            it = str(nd.get("name:it") or "").strip()
            if it and _is_latin(it):
                found = it
            else:
                found = self.wikidata_label_it(str((data.get("extratags") or {}).get("wikidata") or ""))
            break
        if answered:
            self._it_cache_put(key, found)
        return found or name

    def osm_poi(self, lat: float, lon: float) -> Optional[str]:
        r = self.osm_reverse(lat, lon)
        return (r or {}).get("poi") or None

    def _ensure_gn_country(self, cc: str) -> None:
        if not cc or cc in self._poi_trees:
            return
        try:
            db = sqlite3.connect(str(self.poi_cache_path))
            done = db.execute("SELECT 1 FROM gn_done WHERE cc=?", (cc,)).fetchone()
            if not done and not self.offline:
                tmp = self.cache_dir / f"_{cc}.zip"
                if download_file([GEONAMES_BASE + f"{cc}.zip"], tmp, min_bytes=1000, timeout=180):
                    batch = []
                    with zipfile.ZipFile(tmp) as zf:
                        with zf.open(f"{cc}.txt") as f:
                            for raw in io.TextIOWrapper(f, encoding="utf-8"):
                                c = raw.rstrip("\n").split("\t")
                                if len(c) > 8 and c[7] in TOURIST_FEATURE_CODES:
                                    batch.append((int(c[0]), cc, c[1], float(c[4]), float(c[5]), c[7]))
                    db.executemany("INSERT OR REPLACE INTO gn_poi VALUES (?,?,?,?,?,?)", batch)
                    db.execute("INSERT OR REPLACE INTO gn_done VALUES (?)", (cc,))
                    db.commit()
                    tmp.unlink(missing_ok=True)
            rows = db.execute("SELECT name, lat, lon, fcode, id FROM gn_poi WHERE cc=?", (cc,)).fetchall()
            db.close()
            if rows:
                from scipy.spatial import cKDTree
                arr = np.array([(r[1], r[2]) for r in rows])
                self._poi_trees[cc] = (cKDTree(latlon_to_xyz(arr[:, 0], arr[:, 1])), rows)
            else:
                self._poi_trees[cc] = None
        except Exception as e:
            LOG.debug("POI GeoNames %s non disponibili: %s", cc, e)
            self._poi_trees[cc] = None

    def geonames_poi(self, lat: float, lon: float, cc: str, max_km: float = 0.6) -> Optional[str]:
        r = self.geonames_poi_info(lat, lon, cc, max_km)
        return r[0] if r else None

    def geonames_poi_info(self, lat: float, lon: float, cc: str, max_km: float = 0.6) -> Optional[Tuple[str, Any]]:
        """(nome, id GeoNames) del POI turistico GeoNames piu' vicino entro max_km."""
        self._ensure_gn_country(cc)
        t = self._poi_trees.get(cc)
        if not t:
            return None
        tree, rows = t
        dists, idxs = tree.query(latlon_to_xyz(lat, lon), k=min(12, len(rows)))
        for d, i in zip(np.atleast_1d(dists), np.atleast_1d(idxs)):
            if chord_to_km(float(d)) > max_km:
                break
            name, fcode = rows[int(i)][0], rows[int(i)][3]
            if fcode in ACCOMMODATION_FEATURE_CODES or is_accommodation_name(name):
                continue  # la cache puo' contenere hotel scaricati da versioni precedenti
            return name, (rows[int(i)][4] if len(rows[int(i)]) > 4 else None)
        return None

    # ---- mari offshore (Natural Earth) --------------------------------------
    def _load_marine(self) -> None:
        if self._marine is not None:
            return
        self._marine = []
        path = self.cache_dir / "ne_10m_geography_marine_polys.geojson"
        if not path.exists() and not self.offline:
            download_file([b + "ne_10m_geography_marine_polys.geojson" for b in NATURAL_EARTH_MIRRORS], path,
                          min_bytes=100000, timeout=180)
        if not path.exists():
            return
        try:
            gj = json.loads(path.read_text(encoding="utf-8"))
            for ft in gj.get("features", []):
                props = ft.get("properties") or {}
                nm = props.get("name") or props.get("NAME") or ""
                if not nm:
                    continue
                polys = geometry_polygons(ft.get("geometry") or {})
                if not polys:
                    continue
                allpts = np.concatenate([p[0] for p in polys])
                bbox = (allpts[:, 0].min(), allpts[:, 1].min(), allpts[:, 0].max(), allpts[:, 1].max())
                label = translate_marine_name(nm, props.get("name_it") or props.get("NAME_IT"))
                area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                self._marine.append((label, bbox, polys, area))
            self._marine.sort(key=lambda m: m[3])  # prima i bacini piu' piccoli (golfi) poi i mari
        except Exception as e:
            LOG.warning("Poligoni marini non leggibili: %s", e)

    def marine_name(self, lat: float, lon: float) -> Optional[str]:
        self._load_marine()
        for label, bbox, polys, _a in self._marine or []:
            if not (bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]):
                continue
            for rings in polys:
                if point_in_polygon(lon, lat, rings[0]) and not any(point_in_polygon(lon, lat, h) for h in rings[1:]):
                    return label
        return None

    # ---- API principale ------------------------------------------------------
    def lookup(self, lat: float, lon: float, accuracy_m: Optional[float] = None) -> Dict[str, str]:
        """Ritorna {location_name, city_name, country, district, subdivision} in italiano.

        Comune e quartiere vengono da Nominatim (poligoni amministrativi OSM) quando disponibile, altrimenti
        da GeoNames. Se il dispositivo dichiara una precisione GPS scarsa, POI e quartiere vengono omessi
        invece di essere indovinati.
        """
        acc = accuracy_m if accuracy_m is not None and accuracy_m > 0 else None
        city = self.nearest_city(lat, lon)
        if city is not None and city["dist_km"] > 12.0:
            sea = self.marine_name(lat, lon)
            if sea:
                return {"location_name": f"In navigazione • {sea}", "city_name": sea, "country": city["country"],
                        "district": "", "subdivision": ""}
        osm = self.osm_reverse(lat, lon)
        if city is None and not (osm and osm.get("city")):
            label = f"{abs(lat):.3f}°{'N' if lat >= 0 else 'S'}, {abs(lon):.3f}°{'E' if lon >= 0 else 'O'}"
            sea = self.marine_name(lat, lon) if not self.offline or self._marine else None
            if sea:
                return {"location_name": f"In navigazione • {sea}", "city_name": sea, "country": "",
                        "district": "", "subdivision": ""}
            return {"location_name": label, "city_name": f"{lat:.1f}, {lon:.1f}", "country": "",
                    "district": "", "subdivision": ""}
        if osm and osm.get("city"):
            city_name = osm["city"]
            # se OSM non ha il nome italiano risponde in inglese ("Addis Ababa"): si cerca la traduzione
            # italiana in GeoNames, nell'oggetto citta' OSM e in Wikidata ("Addis Abeba")
            try:
                city_name = self.italian_city_name(city_name, (osm.get("cc") or (city or {}).get("cc") or ""),
                                                   lat, lon, city)
            except Exception as e:
                LOG.debug("traduzione del comune fallita: %s", e)
            cc = (osm.get("cc") or (city or {}).get("cc") or "").upper()
            country = self.country_it(cc) if cc else (osm.get("country") or (city or {}).get("country", ""))
        else:
            city_name, cc, country = city["name"], city["cc"], city["country"]
        district = subdivision = ""
        if acc is None or acc <= self.DISTRICT_MAX_ACC_M:
            if osm:
                district, subdivision = osm.get("district") or "", osm.get("subdivision") or ""
            elif city is not None:
                district = self.nearest_district(lat, lon) or ""
        if _same_name(district, city_name):
            district = ""
        poi = None
        if acc is None or acc <= self.POI_MAX_ACC_M:
            poi = (osm or {}).get("poi") or None
            if poi and (osm or {}).get("poi_wd"):  # POI OSM senza name:it: etichetta italiana di Wikidata
                poi = self.wikidata_label_it(osm["poi_wd"]) or poi
            elif not poi and cc:
                # i nomi dei POI GeoNames sono spesso in inglese: si cerca l'etichetta italiana su Wikidata
                gp = self.geonames_poi_info(lat, lon, cc)
                if gp:
                    poi = gp[0]
                    if not self.offline and gp[1] is not None:
                        poi = self.wikidata_label_it(self.wikidata_qid_for_geonames(gp[1])) or poi
        if poi and (_same_name(poi, city_name) or _same_name(poi, district) or is_accommodation_name(poi)):
            poi = None
        place = f"{district}, {city_name}" if district else city_name
        place = f"{place}, {country}" if country else place
        loc = f"{poi} • {place}" if poi else place
        return {"location_name": loc, "city_name": city_name, "country": country, "district": district,
                "subdivision": subdivision}


NOMINATIM_LANGS = "it,en"  # italiano; se manca, inglese (sempre in caratteri latini) invece del nome locale


def _is_latin(s: Optional[str]) -> bool:
    """True se tutte le lettere del testo sono dell'alfabeto latino (accenti compresi)."""
    for ch in s or "":
        if ch.isalpha():
            try:
                if "LATIN" not in unicodedata.name(ch):
                    return False
            except ValueError:
                return False
    return True


_PLACE_TEXT_FIELDS = ("poi", "district", "subdivision", "city")
OSM_REV_VERSION = 2  # 2 = v5.14.1: prima "it", nome locale prima dell'inglese per i POI


def _raw_has_non_latin(data: Mapping[str, Any]) -> bool:
    """True se la risposta Nominatim ha nomi (indirizzo o oggetto) non in caratteri latini."""
    vals = [v for k, v in (data.get("address") or {}).items() if isinstance(v, str) and k not in ("postcode",)]
    vals.append(str(data.get("name") or ""))
    return any(not _is_latin(v) for v in vals)


def _has_non_latin_fields(d: Mapping[str, Any]) -> bool:
    return any(not _is_latin(d.get(k) or "") for k in _PLACE_TEXT_FIELDS)


def _latin_only_fields(d: Mapping[str, Any]) -> Dict[str, Any]:
    """Svuota i campi di luogo non in caratteri latini (il comune ricade poi sul nome GeoNames)."""
    out = dict(d)
    for k in _PLACE_TEXT_FIELDS + ("country",):
        if not _is_latin(out.get(k) or ""):
            out[k] = ""
    return out


def _fold_name(s: Optional[str]) -> str:
    """Nome senza accenti, minuscolo, con trattini/apostrofi come spazi: per confrontare "Kraków" e "Krakow"."""
    t = unicodedata.normalize("NFKD", s or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[-'’`.]", " ", t).split())


def _same_name(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and bool(b) and _fold_name(a) == _fold_name(b)


_SUBDIVISION_RE = re.compile(r"^(municipio|municipalit[aà]|circoscrizione|circ\.|quartiere\s+[ivxlcdm\d]+$|zona\s+\d+$|"
                             r"arrondissement|bezirk|distrito|district\s+\d+|.*\bward\s+\d+$)", re.IGNORECASE)


def parse_nominatim_reverse(data: Mapping[str, Any], lat: Optional[float] = None, lon: Optional[float] = None) -> Dict[str, Any]:
    """Estrae comune, quartiere, municipio e POI dalla risposta jsonv2 di Nominatim /reverse.

    - comune: city > town > village > municipality (in Italia 'municipality' e' a volte il comune dei paesini)
    - quartiere: suburb > quarter > neighbourhood > hamlet (frazione) > city_block
    - municipio/circoscrizione: city_district > borough; un 'suburb' chiamato "Municipio ..." viene spostato qui
    - POI solo se turistico e se il punto cade dentro (o a < 150 m da) l'oggetto restituito
    """
    addr = {k: v for k, v in dict(data.get("address") or {}).items() if isinstance(v, str) and _is_latin(v)}
    city = next((addr[k] for k in ("city", "town", "village", "municipality") if addr.get(k)), "")
    sub_cands = [addr[k] for k in ("city_district", "borough") if addr.get(k)]
    dist_cands = [addr[k] for k in ("suburb", "quarter", "neighbourhood", "hamlet", "city_block") if addr.get(k)]
    subdivision = ""
    for c in sub_cands + [d for d in dist_cands if _SUBDIVISION_RE.match(d)]:
        subdivision = c
        break
    district = next((d for d in dist_cands if not _SUBDIVISION_RE.match(d) and not _same_name(d, city)), "")
    if not city and district:  # fuori dai centri abitati: la frazione fa da localita'
        city, district = district, ""
    if not city:
        city = addr.get("county") or ""
    cat = (data.get("category") or data.get("class") or "").lower()
    typ = (data.get("type") or "").lower()
    nd = data.get("namedetails") or {}
    nm_it = str(nd.get("name:it") or "").strip()
    # nome locale prima dell'inglese: in Italia e' gia' italiano ("Fortezza del Priamar", non "Priamar Fortress");
    # all'estero l'etichetta italiana arriva poi da Wikidata (poi_wd)
    nm = next((str(n).strip() for n in (nd.get("name:it"), nd.get("name"), data.get("name"), nd.get("name:en"),
                                         nd.get("int_name"), nd.get("name:latin"))
               if n and str(n).strip() and _is_latin(str(n))), "")
    poi = ""
    if (nm and (cat in ("tourism", "natural", "historic", "leisure") or typ in TOURIST_OSM_TYPES)
            and typ not in ACCOMMODATION_OSM_TYPES and not is_accommodation_name(nm)):
        near = True
        if lat is not None and lon is not None:
            bb = data.get("boundingbox")
            try:
                s_, n_, w_, e_ = (float(x) for x in bb)
                pad = 0.0014  # ~150 m
                near = (s_ - pad <= lat <= n_ + pad) and (w_ - pad / max(0.2, math.cos(math.radians(lat))) <= lon
                                                          <= e_ + pad / max(0.2, math.cos(math.radians(lat))))
            except Exception:
                try:
                    near = haversine_km(lat, lon, float(data["lat"]), float(data["lon"])) <= 0.15
                except Exception:
                    near = True
        if near and not _same_name(nm, city) and not _same_name(nm, district):
            poi = nm
    wd = str((data.get("extratags") or {}).get("wikidata") or "") if poi and not (nm_it and poi == nm_it) else ""
    return {"poi": poi, "poi_wd": wd, "district": district, "subdivision": subdivision, "city": city,
            "country": addr.get("country") or "", "cc": (str((data.get("address") or {}).get("country_code") or "")).upper()}

# =============================================================================
#  Analisi AI: visi sorridenti (YuNet), animali (MobileNetV2), qualita'
# =============================================================================
YUNET_FILE = "face_detection_yunet_2023mar.onnx"
YUNET_URLS = [
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
]
MOBILENET_URLS = [
    "https://github.com/onnx/models/raw/main/validated/vision/classification/mobilenet/model/mobilenetv2-12.onnx",
    "https://github.com/onnx/models/raw/main/vision/classification/mobilenet/model/mobilenetv2-12.onnx",
    "https://huggingface.co/onnxmodelzoo/mobilenetv2-12/resolve/main/mobilenetv2-12.onnx",
    "https://huggingface.co/webml/models/resolve/main/mobilenetv2-12.onnx",
]


class YuNetSmileFaceDetector:
    """Rilevatore di volti YuNet (cv2.FaceDetectorYN) con stima del sorriso dai 5 landmark.

    Fallback Haar solo se cv2.CascadeClassifier e cv2.data esistono (rimossi in OpenCV 5.0).
    """

    MIN_AREA_FRAC = 0.0025  # scarta volti < 0.25% dell'area del frame

    def __init__(self, models_dir: Path = MODELS_DIR, offline: bool = False):
        self.yunet = None
        self.haar_face = None
        self.haar_smile = None
        self._lock = threading.Lock()
        model = Path(models_dir) / YUNET_FILE
        if hasattr(cv2, "FaceDetectorYN"):
            if model.exists() or (not offline and download_file(YUNET_URLS, model, min_bytes=50000)):
                try:
                    self.yunet = cv2.FaceDetectorYN.create(str(model), "", (320, 320), 0.75, 0.3, 50)
                except Exception as e:
                    LOG.warning("YuNet non inizializzabile: %s", e)
                    self.yunet = None
        if self.yunet is None and hasattr(cv2, "CascadeClassifier") and hasattr(cv2, "data"):
            try:
                base = Path(cv2.data.haarcascades)
                self.haar_face = cv2.CascadeClassifier(str(base / "haarcascade_frontalface_default.xml"))
                self.haar_smile = cv2.CascadeClassifier(str(base / "haarcascade_smile.xml"))
                if self.haar_face.empty():
                    self.haar_face = None
            except Exception:
                self.haar_face = None
        if self.yunet is None and self.haar_face is None:
            LOG.warning("Nessun rilevatore di volti disponibile (YuNet non scaricato, Haar assente in OpenCV %s)",
                        cv2.__version__)

    @property
    def available(self) -> bool:
        return self.yunet is not None or self.haar_face is not None

    @staticmethod
    def smile_from_landmarks(face: np.ndarray, img: np.ndarray) -> float:
        """Stima smile_score [0..1] da: larghezza bocca / distanza interoculare, risalita della bocca
        rispetto al naso, luminosita'/contrasto dei denti nella ROI della bocca."""
        re_, le_ = face[4:6], face[6:8]
        nose, mr, ml = face[8:10], face[10:12], face[12:14]
        iod = float(np.linalg.norm(le_ - re_))
        if iod < 4:
            return 0.0
        mouth_w = float(np.linalg.norm(ml - mr))
        ratio = mouth_w / iod
        s_width = float(np.clip((ratio - 0.78) / (1.10 - 0.78), 0, 1))
        mouth_y = (mr[1] + ml[1]) / 2.0
        rise = (mouth_y - nose[1]) / iod  # bocca piu' vicina al naso = angoli sollevati
        s_rise = float(np.clip((0.62 - rise) / (0.62 - 0.40), 0, 1))
        s_teeth = 0.0
        try:
            h, w = img.shape[:2]
            cx, cy = (mr[0] + ml[0]) / 2.0, mouth_y
            hw, hh = mouth_w * 0.55, max(3.0, iod * 0.22)
            x0, x1 = int(max(0, cx - hw)), int(min(w, cx + hw))
            y0, y1 = int(max(0, cy - hh)), int(min(h, cy + hh))
            if x1 - x0 > 3 and y1 - y0 > 3:
                roi = img[y0:y1, x0:x1]
                hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
                v = hsv[:, :, 2].astype(np.float32)
                s = hsv[:, :, 1].astype(np.float32)
                face_v = float(np.median(v))
                teeth = (v > max(150.0, face_v * 1.15)) & (s < 70)
                frac = float(teeth.mean())
                contrast = float(v.std()) / 64.0
                s_teeth = float(np.clip(frac * 4.0, 0, 1) * 0.7 + np.clip(contrast, 0, 1) * 0.3)
        except Exception:
            s_teeth = 0.0
        return float(np.clip(0.45 * s_width + 0.30 * s_rise + 0.25 * s_teeth, 0, 1))

    def detect(self, img: np.ndarray, max_side: int = 640, min_area: Optional[float] = None) -> List[Dict[str, Any]]:
        """Ritorna i volti: box normalizzato, centro, score, smile, points (occhi, naso, angoli della bocca)."""
        min_area = self.MIN_AREA_FRAC if min_area is None else min_area
        h, w = img.shape[:2]
        scale = float(max_side) / max(h, w) if max(h, w) > max_side else 1.0
        small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale != 1 else img
        sh, sw = small.shape[:2]
        faces_out: List[Dict[str, Any]] = []
        if self.yunet is not None:
            with self._lock:
                self.yunet.setInputSize((sw, sh))
                bgr = cv2.cvtColor(small, cv2.COLOR_RGB2BGR)
                _, faces = self.yunet.detect(bgr)
            if faces is not None:
                for f in np.asarray(faces).reshape(-1, 15):
                    x, y, fw, fh = [float(v) for v in f[:4]]
                    if fw * fh < min_area * sw * sh:
                        continue
                    faces_out.append({"box": [x / sw, y / sh, fw / sw, fh / sh], "score": float(f[14]),
                                      "smile": self.smile_from_landmarks(f, small),
                                      "points": [[float(f[i]) / sw, float(f[i + 1]) / sh] for i in range(4, 14, 2)]})
        elif self.haar_face is not None:
            gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
            for (x, y, fw, fh) in self.haar_face.detectMultiScale(gray, 1.1, 5, minSize=(24, 24)):
                if fw * fh < min_area * sw * sh:
                    continue
                smile = 0.0
                if self.haar_smile is not None:
                    roi = gray[y + fh // 2:y + fh, x:x + fw]
                    sm = self.haar_smile.detectMultiScale(roi, 1.7, 20, minSize=(max(8, fw // 5), max(6, fh // 10)))
                    smile = 0.8 if len(sm) else 0.0
                faces_out.append({"box": [x / sw, y / sh, fw / sw, fh / sh], "score": 0.8, "smile": smile,
                                  "points": [[(x + fw * px) / sw, (y + fh * py) / sh] for px, py in  # posizioni tipiche
                                             ((0.3, 0.38), (0.7, 0.38), (0.5, 0.58), (0.35, 0.78), (0.65, 0.78))]})
        for fo in faces_out:
            b = fo["box"]
            fo["center"] = [b[0] + b[2] / 2.0, b[1] + b[3] / 2.0]
        return faces_out


class AnimalDetectorONNX:
    """Probabilita' di presenza di animali con MobileNetV2 (ImageNet): somma softmax classi 0..397."""

    def __init__(self, models_dir: Path = MODELS_DIR, offline: bool = False):
        self.net = None
        self._lock = threading.Lock()
        model = Path(models_dir) / "mobilenetv2-12.onnx"
        if model.exists() or (not offline and download_file(MOBILENET_URLS, model, min_bytes=1000000)):
            try:
                self.net = cv2.dnn.readNetFromONNX(str(model))
            except Exception as e:
                LOG.warning("MobileNetV2 non caricabile: %s", e)
                self.net = None

    @property
    def available(self) -> bool:
        return self.net is not None

    def animal_prob(self, img: np.ndarray) -> float:
        if self.net is None:
            return 0.0
        x = cv2.resize(img, (224, 224), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        x = (x - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
        blob = np.ascontiguousarray(x.transpose(2, 0, 1)[None])
        try:
            with self._lock:
                self.net.setInput(blob)
                out = np.asarray(self.net.forward()).reshape(-1)
        except Exception as e:
            LOG.debug("MobileNet errore: %s", e)
            return 0.0
        out = out - out.max()
        p = np.exp(out)
        p /= p.sum()
        return float(np.clip(p[:398].sum(), 0, 1))


def sharpness_exposure(img: np.ndarray, face_box: Optional[Sequence[float]] = None) -> Tuple[float, float, float]:
    """(sharp_norm, exposure_score, laplacian_var). Nitidezza misurata sul volto se presente
    (i ritratti con bokeh non sono penalizzati), altrimenti sul 70% centrale."""
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if img.ndim == 3 else img
    h, w = gray.shape[:2]
    if max(h, w) > 1024:
        s = 1024.0 / max(h, w)
        gray = cv2.resize(gray, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
        h, w = gray.shape[:2]
    if face_box is not None:
        x, y, bw, bh = face_box
        x0, y0 = int(max(0, (x - bw * 0.1) * w)), int(max(0, (y - bh * 0.1) * h))
        x1, y1 = int(min(w, (x + bw * 1.1) * w)), int(min(h, (y + bh * 1.1) * h))
        roi = gray[y0:y1, x0:x1] if (x1 - x0 > 8 and y1 - y0 > 8) else gray
    else:
        roi = gray[int(h * 0.15):int(h * 0.85), int(w * 0.15):int(w * 0.85)]
    lap = float(cv2.Laplacian(roi, cv2.CV_64F).var())
    sharp = float(1.0 - math.exp(-lap / 250.0))
    g = gray.astype(np.float32) / 255.0
    mean, std = float(g.mean()), float(g.std())
    clip_hi, clip_lo = float((g > 0.98).mean()), float((g < 0.02).mean())
    expo = (1.0 - min(1.0, abs(mean - 0.48) / 0.40)) * 0.6 + min(1.0, std / 0.22) * 0.4
    expo -= min(0.4, (clip_hi + clip_lo) * 1.5)
    return sharp, float(np.clip(expo, 0, 1)), lap


def compute_quality_score(sharp: float, expo: float, faces: int, smile: float, animal: float, is_v1: bool) -> float:
    score = 0.30 * sharp + 0.20 * expo + 0.10 * min(faces, 3) / 3.0 + 0.30 * smile + 0.30 * animal
    if is_v1:
        score += 0.10
    if sharp < 0.12:
        score -= 0.35  # foto molto sfocata
    elif sharp < 0.25:
        score -= 0.10
    return round(float(max(0.0, score)), 4)


class AIAnalyzer:
    def __init__(self, offline: bool = False, models_dir: Path = MODELS_DIR):
        self.faces = YuNetSmileFaceDetector(models_dir, offline)
        self.animals = AnimalDetectorONNX(models_dir, offline)

    def analyze_image(self, img: np.ndarray, is_v1: bool = False) -> Dict[str, Any]:
        faces = self.faces.detect(img) if self.faces.available else []
        face_box = face_center = None
        smile = 0.0
        if faces:
            main = max(faces, key=lambda f: f["box"][2] * f["box"][3])
            xs = [f["box"][0] for f in faces]
            ys = [f["box"][1] for f in faces]
            xe = [f["box"][0] + f["box"][2] for f in faces]
            ye = [f["box"][1] + f["box"][3] for f in faces]
            face_box = [min(xs), min(ys), max(xe) - min(xs), max(ye) - min(ys)]  # box che include tutti i volti
            face_center = [face_box[0] + face_box[2] / 2.0, face_box[1] + face_box[3] / 2.0]
            smile = max(f["smile"] for f in faces)
            sharp, expo, lap = sharpness_exposure(img, main["box"])
        else:
            sharp, expo, lap = sharpness_exposure(img, None)
        animal = self.animals.animal_prob(img) if self.animals.available else 0.0
        return {"face_count": len(faces), "face_box": face_box, "face_center": face_center, "smile_score": round(smile, 3),
                "animal_prob": round(animal, 3), "sharpness": round(sharp, 3), "exposure": round(expo, 3),
                "lap_var": round(lap, 1), "quality_score": compute_quality_score(sharp, expo, len(faces), smile, animal, is_v1)}


# =============================================================================
#  Video: probe frame verticale reale, lettore FFmpeg diretto, pool LRU, audio
# =============================================================================
SAR_FILTER = "scale='trunc(iw*sar/2)*2':ih,setsar=1"
ROTATE_FILTERS = {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}  # rotazione oraria

# --- colore: HDR (HLG/PQ) e Display P3 degli iPhone -> BT.709, il colore dei filmati finali ---
_RE_VCOLOR = re.compile(r"(yuvj?\d{3}p\w*|nv12|p010\w*)\(([^()]*)\)")
_COLOR_MATRICES = {"bt709": "bt709", "bt2020nc": "bt2020", "bt2020c": "bt2020", "smpte170m": "smpte170m", "bt470bg": "smpte170m",
                   "fcc": "fcc", "smpte240m": "smpte240m"}
_LUT_SIZE = 49
_LUT_VERSION = 2
# BT.2408 mette il bianco a 203 nit, ma gli iPhone registrano piu' chiaro: con 203 cielo e nuvole vere uscivano quasi bianchi
HDR_WHITE_NITS = 340.0
_LUT_LOCK = threading.Lock()
_VIDEO_COLOR_CACHE: Dict[Tuple[str, float], "VideoColor"] = {}


@dataclass(frozen=True)
class VideoColor:
    matrix: str = ""  # valore di in_color_matrix per il filtro scale
    lut: str = ""     # "hlg", "pq", "p3" oppure "" (gia' BT.709)


def parse_video_color(stream_line: str) -> VideoColor:
    """Colore di un video dalla riga "Stream ... Video:" di ffmpeg, es. yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67)."""
    dims = re.search(r"\b(\d{2,5})x(\d{2,5})\b", stream_line)
    hd = bool(dims) and max(int(dims.group(1)), int(dims.group(2))) >= 1280
    space = prim = trc = ""
    m = _RE_VCOLOR.search(stream_line)
    if m:
        for part in (x.strip() for x in m.group(2).split(",")):
            if part.count("/") == 2:
                space, prim, trc = part.split("/")
            elif part in _COLOR_MATRICES:  # ffmpeg scrive un solo nome quando i tre valori coincidono
                space = prim = trc = part
    # senza indicazioni ffmpeg userebbe BT.601 anche per l'HD, che invece e' BT.709
    matrix = _COLOR_MATRICES.get(space, "bt709" if hd else "smpte170m")
    lut = {"arib-std-b67": "hlg", "smpte2084": "pq"}.get(trc, "p3" if prim in ("smpte432", "smpte431") else "")
    return VideoColor(matrix, lut)


def video_color(path: Path | str) -> VideoColor:
    p = str(path)
    try:
        key = (p, os.path.getmtime(p))
    except OSError:
        return VideoColor()
    if key not in _VIDEO_COLOR_CACHE:
        color = VideoColor()
        try:
            txt = run_ffmpeg(["-i", p], timeout=60).stderr.decode("utf-8", errors="replace")
            line = next((ln for ln in txt.splitlines() if _RE_VSTREAM.search(ln)), "")
            if line:
                color = parse_video_color(line)
        except Exception as e:
            LOG.warning("Colore del video non leggibile %s: %s", p, e)
        _VIDEO_COLOR_CACHE[key] = color
    return _VIDEO_COLOR_CACHE[key]


def convert_to_bt709(rgb: np.ndarray, kind: str) -> np.ndarray:
    """RGB 0..1 codificato HLG, PQ (primarie BT.2020) o Display P3 -> RGB 0..1 BT.709 per schermi normali."""
    v = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
    if kind == "p3":
        lin = v ** 2.2
        to709 = np.array([[1.2249, -0.2247, 0.0], [-0.0420, 1.0419, 0.0], [-0.0197, -0.0786, 1.0979]])
    else:
        if kind == "hlg":  # BT.2100: segnale -> luce di scena -> schermo da 1000 nit (gamma 1.2)
            a, b, c = 0.17883277, 0.28466892, 0.55991073
            scene = np.where(v <= 0.5, v * v / 3.0, (np.exp((v - c) / a) + b) / 12.0)
            ys = scene @ np.array([0.2627, 0.6780, 0.0593])
            nits = 1000.0 * scene * np.maximum(ys, 1e-9)[..., None] ** 0.2
        else:
            q = v ** (1 / 78.84375)
            nits = 10000.0 * (np.maximum(q - 0.8359375, 0.0) / (18.8515625 - 18.6875 * q)) ** (1 / 0.1593017578125)
        lin = nits / HDR_WHITE_NITS
        to709 = np.array([[1.6605, -0.5876, -0.0728], [-0.1246, 1.1329, -0.0083], [-0.0182, -0.1006, 1.1187]])
    lin = lin @ (to709 / to709.sum(axis=1, keepdims=True)).T  # i grigi restano grigi
    luma = np.maximum(lin @ np.array([0.2126, 0.7152, 0.0722]), 0.0)[..., None]
    low = lin.min(axis=-1, keepdims=True)  # colori fuori gamma: meno saturi quanto basta, senza cambiare tinta
    lin = luma + (lin - luma) * np.where(low < 0, luma / np.maximum(luma - low, 1e-12), 1.0)
    if kind != "p3":  # sotto il ginocchio la luce resta com'e', sopra le alte luci sono compresse fino a 1000 nit
        knee = 0.5
        peak = (1000.0 / HDR_WHITE_NITS - knee) / (1.0 - knee)

        def curve(x: np.ndarray) -> np.ndarray:
            u = np.clip((x - knee) / (1.0 - knee), 0.0, peak)
            return np.where(x <= knee, x, knee + (1.0 - knee) * u * (1.0 + u / peak ** 2) / (1.0 + u))

        top = np.maximum(lin.max(axis=-1, keepdims=True), 1e-9)
        lin = 0.5 * lin * curve(top) / top + 0.5 * curve(lin)  # meta' conserva la tinta, meta' schiarisce le luci come una pellicola
    return np.clip(lin, 0.0, 1.0) ** (1 / 2.2)


def color_lut_file(kind: str) -> Path:
    """Tabella .cube per il filtro lut3d di ffmpeg, calcolata una volta e tenuta in cache."""
    path = CACHE_ROOT / "luts" / f"{kind}_bt709_v{_LUT_VERSION}_{_LUT_SIZE}.cube"
    with _LUT_LOCK:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            ax = np.linspace(0.0, 1.0, _LUT_SIZE)
            b, g, r = np.meshgrid(ax, ax, ax, indexing="ij")  # nel formato .cube il rosso varia per primo
            table = convert_to_bt709(np.stack([r, g, b], axis=-1).reshape(-1, 3), kind)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            with open(tmp, "w", encoding="ascii") as f:
                f.write(f"LUT_3D_SIZE {_LUT_SIZE}\n")
                np.savetxt(f, table, fmt="%.6f")
            os.replace(tmp, path)
    return path


def _filter_path(path: Path) -> str:
    """Percorso come valore di un'opzione dentro -vf (due livelli di protezione: opzione e catena di filtri)."""
    s = re.sub(r"([\\':])", r"\\\1", str(path).replace("\\", "/"))
    return re.sub(r"([\\'\[\],;])", r"\\\1", s)


def video_convert_filters(color: VideoColor, size: str = "", sharpen: float = 0.0, enlarge: bool = False) -> List[str]:
    """Filtri ffmpeg: ridimensiona, applica la nitidezza alla sola luminanza e porta i colori in RGB BT.709."""
    flags = "flags=lanczos+accurate_rnd+full_chroma_int"
    matrix = f"in_color_matrix={color.matrix}:" if color.matrix else ""
    if color.lut and enlarge:  # la tabella dei colori costa per pixel: prima di ingrandire
        rgb = video_convert_filters(color)
        return rgb + [f"scale={size}:out_color_matrix=bt709:out_range=tv:{flags}", "format=yuv444p10",
                      f"unsharp=5:5:{sharpen:.3f}:5:5:0", f"scale=in_color_matrix=bt709:in_range=tv:{flags}", "format=gbrp"]
    keep = f"{matrix}out_color_matrix={color.matrix}:" if color.matrix else ""
    vf: List[str] = []
    depth = "10" if color.lut else ""
    if sharpen > 0.01:
        vf += [f"scale={size + ':' if size else ''}{keep}{flags}", f"format=yuv444p{depth}", f"unsharp=5:5:{sharpen:.3f}:5:5:0"]
        size = ""
    vf += [f"scale={size + ':' if size else ''}{matrix}{flags}", f"format=gbrp{depth}"]
    if color.lut:
        vf.append(f"lut3d=file={_filter_path(color_lut_file(color.lut))}:interp=tetrahedral")
    return vf


VIDEO_SHARPNESS = {"no": 0.0, "leggera": 0.5, "normale": 1.0, "forte": 1.6}


def video_sharpen_amount(level: str, zoom: float) -> float:
    """Intensita' per il filtro unsharp: cresce con l'ingrandimento, che e' cio' che ammorbidisce l'immagine."""
    return VIDEO_SHARPNESS.get(level, 1.0) * float(np.interp(zoom, [0.5, 1.0, 2.0], [0.2, 0.35, 0.8]))


def probe_video_upright_frame(path: Path | str, t: float = 0.5) -> Optional[np.ndarray]:
    """Estrae 1 frame PNG (autorotazione displaymatrix + correzione SAR) per conoscere le dimensioni
    reali di visualizzazione. Ritorna RGB uint8 o None."""
    vf = ",".join([SAR_FILTER] + video_convert_filters(video_color(path)))
    for tt in (t, 0.0):
        try:
            res = run_ffmpeg(["-ss", f"{max(0.0, tt):.3f}", "-i", str(path), "-frames:v", "1", "-vf", vf,
                              "-f", "image2pipe", "-vcodec", "png", "-"], timeout=60)
            if res.returncode == 0 and res.stdout:
                with Image.open(io.BytesIO(res.stdout)) as im:
                    return np.asarray(im.convert("RGB"), dtype=np.uint8).copy()
        except Exception as e:
            LOG.debug("probe frame fallito %s: %s", path, e)
    return None


class DirectFFmpegSegmentReader:
    """Decodifica diretta di un segmento video via pipe ffmpeg rawvideo rgb24 (niente VideoFileClip).

    Il filtro scale='trunc(iw*sar/2)*2':ih,setsar=1 elimina deformazioni da SAR != 1:1, l'autorotazione
    di ffmpeg applica la displaymatrix. HDR e Display P3 diventano BT.709 (vedi video_convert_filters).
    Facoltativo: crop (x, y, w, h), scala finale out_size e nitidezza (livello di VIDEO_SHARPNESS).
    """

    def __init__(self, path: Path | str, start: float, duration: float, fps: float,
                 src_size: Tuple[int, int], crop: Optional[Tuple[int, int, int, int]] = None,
                 out_size: Optional[Tuple[int, int]] = None, rotate: int = 0, sharpness: str = "no"):
        self.path = str(path)
        self.sharpness = sharpness
        self.rotate = int(rotate or 0) % 360  # src_size e crop si riferiscono al video gia' ruotato
        self.start = max(0.0, float(start))
        self.duration = max(0.05, float(duration))
        self.fps = float(fps)
        self.src_w, self.src_h = src_size
        self.crop = crop
        self.out_w, self.out_h = out_size if out_size else ((crop[2], crop[3]) if crop else src_size)
        self.out_w -= self.out_w % 2
        self.out_h -= self.out_h % 2
        self.proc: Optional[subprocess.Popen] = None
        self.index = -1
        self.last: Optional[np.ndarray] = None
        self.frame_bytes = self.out_w * self.out_h * 3

    def _open(self) -> None:
        self.close()
        vf = [SAR_FILTER]
        if self.rotate:
            vf.append(ROTATE_FILTERS[self.rotate])
        if self.crop:
            x, y, w, h = self.crop
            vf.append(f"crop={w}:{h}:{x}:{y}")
        vf.append(f"fps={self.fps}")  # prima di scala e colori: i fotogrammi scartati non costano nulla
        zoom = self.out_h / max(1, self.crop[3] if self.crop else self.src_h)
        vf += video_convert_filters(video_color(self.path), f"{self.out_w}:{self.out_h}",
                                    video_sharpen_amount(self.sharpness, zoom), enlarge=zoom > 1.0)
        cmd = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{self.start:.3f}",
               "-i", self.path, "-t", f"{self.duration + 0.5:.3f}", "-an", "-vf", ",".join(vf),
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=self.frame_bytes * 2,
                                     **_popen_kwargs())
        self.index = -1

    def _read_one(self) -> Optional[np.ndarray]:
        if self.proc is None or self.proc.stdout is None:
            return None
        buf = self.proc.stdout.read(self.frame_bytes)
        if not buf or len(buf) < self.frame_bytes:
            return None
        self.index += 1
        return np.frombuffer(buf, dtype=np.uint8).reshape(self.out_h, self.out_w, 3)

    def get_frame(self, t_local: float) -> np.ndarray:
        target = int(max(0.0, t_local) * self.fps + 1e-6)
        if self.proc is None or target < self.index:
            self._open()
        while self.index < target:
            fr = self._read_one()
            if fr is None:
                break
            self.last = fr
        if self.last is None:
            self.last = np.zeros((self.out_h, self.out_w, 3), np.uint8)
        return self.last

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.stdout.close()  # type: ignore[union-attr]
            except Exception:
                pass
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass
            self.proc = None


class VideoReaderPool:
    """Pool LRU a 2 slot di DirectFFmpegSegmentReader (bastano per i crossfade tra due video)."""

    def __init__(self, slots: int = 2):
        self.slots = slots
        self.readers: "OrderedDict[Any, DirectFFmpegSegmentReader]" = OrderedDict()

    def get(self, key: Any, factory: Callable[[], DirectFFmpegSegmentReader]) -> DirectFFmpegSegmentReader:
        if key in self.readers:
            self.readers.move_to_end(key)
            return self.readers[key]
        while len(self.readers) >= self.slots:
            _, old = self.readers.popitem(last=False)
            old.close()
        r = factory()
        self.readers[key] = r
        return r

    def close_all(self) -> None:
        for r in self.readers.values():
            r.close()
        self.readers.clear()


def extract_audio_array(path: Path | str, start: float = 0.0, duration: Optional[float] = None,
                        sr: int = AUDIO_SR) -> Optional[np.ndarray]:
    """Decodifica audio (stereo f32le 44.1kHz) via ffmpeg. Ritorna array (N, 2) float32 o None."""
    args = []
    if start > 0:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(path)]
    if duration is not None:
        args += ["-t", f"{duration:.3f}"]
    args += ["-vn", "-ac", "2", "-ar", str(sr), "-f", "f32le", "-acodec", "pcm_f32le", "-"]
    try:
        res = run_ffmpeg(["-loglevel", "error"] + args, timeout=600)
    except Exception as e:
        LOG.warning("Audio non estraibile da %s: %s", path, e)
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    arr = np.frombuffer(res.stdout, dtype=np.float32)
    if arr.size < 2:
        return None
    return arr[: arr.size // 2 * 2].reshape(-1, 2).copy()


def find_video_highlight(path: Path, duration: float, clip_len: float, size: Tuple[int, int],
                         faces: Optional[YuNetSmileFaceDetector] = None) -> Tuple[float, float, float]:
    """Cerca il segmento migliore (movimento + nitidezza + esposizione + volti/sorrisi). Ritorna (start, end, score)."""
    if duration <= clip_len + 0.3:
        return 0.0, duration, 0.0
    sw = 320
    sh = max(2, int(round(size[1] * sw / max(1, size[0]) / 2)) * 2)
    sample_fps = 2.0 if duration < 300 else 1.0
    reader = DirectFFmpegSegmentReader(path, 0.0, duration, sample_fps, size, out_size=(sw, sh))
    times, motion, sharp, expo, face_s = [], [], [], [], []
    prev = None
    n = int(duration * sample_fps)
    try:
        for i in range(n):
            fr = reader.get_frame(i / sample_fps)
            if reader.index < i:
                break
            g = cv2.cvtColor(fr, cv2.COLOR_RGB2GRAY).astype(np.float32)
            motion.append(0.0 if prev is None else float(np.mean(np.abs(g - prev))) / 255.0)
            prev = g
            s, e, _ = sharpness_exposure(fr)
            sharp.append(s)
            expo.append(e)
            fsc = 0.0
            if faces is not None and faces.available and i % max(1, int(sample_fps)) == 0:
                fl = faces.detect(fr)
                if fl:
                    fsc = 0.5 + 0.5 * max(f["smile"] for f in fl)
            face_s.append(fsc)
            times.append(i / sample_fps)
    finally:
        reader.close()
    if len(times) < 3:
        return 0.0, min(duration, clip_len), 0.0
    mo = np.array(motion)
    mo_n = np.clip(mo / (np.percentile(mo, 90) + 1e-6), 0, 1.5)
    mo_score = 1.0 - np.abs(mo_n - 0.55) / 0.95  # movimento moderato > fermo o mosso
    sc = 0.30 * mo_score + 0.30 * np.array(sharp) + 0.15 * np.array(expo) + 0.25 * np.array(face_s)
    win = max(1, int(clip_len * sample_fps))
    if len(sc) <= win:
        return 0.0, min(duration, clip_len), float(sc.mean())
    csum = np.concatenate([[0.0], np.cumsum(sc)])
    means = (csum[win:] - csum[:-win]) / win
    best = int(np.argmax(means))
    start = float(times[best])
    start = min(start, max(0.0, duration - clip_len))
    return round(start, 2), round(min(duration, start + clip_len), 2), float(means[best])


# =============================================================================
#  Progresso con ETA (log ogni 10%)
# =============================================================================
class ProgressLogger:
    def __init__(self, label: str, total: int, step_pct: float = 10.0):
        self.label = label
        self.total = max(1, int(total))
        self.step = step_pct
        self.t0 = time.time()
        self.next_pct = step_pct
        self.fine = os.environ.get("MV_PROGRESS_FINE") == "1"
        self.next_fine = 1.0

    def update(self, done: int) -> None:
        pct = 100.0 * done / self.total
        el = time.time() - self.t0
        eta = el / done * (self.total - done) if done > 0 else 0.0
        if self.fine and pct >= self.next_fine:
            print(f"[PROGRESS] {self.label} {pct:.1f}% ETA {fmt_hms(eta)}", flush=True)
            while self.next_fine <= pct:
                self.next_fine += 1.0
        if pct + 1e-9 >= self.next_pct or done >= self.total:
            LOG.info("%s: %3.0f%% (%d/%d) trascorso %s, ETA %s", self.label, pct, done, self.total, fmt_hms(el), fmt_hms(eta))
            if not self.fine:
                print(f"[PROGRESS] {self.label} {pct:.1f}% ETA {fmt_hms(eta)}", flush=True)
            while self.next_pct <= pct + 1e-9:
                self.next_pct += self.step


# =============================================================================
#  Analisi dei media -> TimelineEntry
# =============================================================================
def _entry_id(path: Path) -> str:
    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]


def _name_fields(path: Path) -> Dict[str, Any]:
    """Campi di TimelineEntry che dipendono solo dal nome del file."""
    return {"id": _entry_id(path), "path": str(path.resolve()), "prefix": file_prefix(path), "is_v1": is_v1_name(path)}


def analyze_photo(path: Path, media_dir: Path, ai: Optional[AIAnalyzer], straighten: bool) -> TimelineEntry:
    meta = extract_photo_metadata(path)
    ts, src = resolve_photo_timestamp(meta, path)
    e = TimelineEntry(id=_entry_id(path), kind="photo", path=str(path.resolve()), rel_path=str(path.relative_to(media_dir)),
                      lat=meta["lat"], lon=meta["lon"], width=meta["width"], height=meta["height"],
                      is_v1=is_v1_name(path), prefix=file_prefix(path), timestamp_source=src,
                      device=meta.get("device") or "", gps_accuracy_m=meta.get("gps_accuracy"))
    e.set_dt(ts)
    try:
        img = load_image_rgb(path, max_side=1280)
        e.height, e.width = img.shape[:2] if not e.width else (e.height, e.width)
        e.is_vertical = img.shape[0] > img.shape[1] * 1.05
        e.dhash = dhash_hex(img)
        if ai is not None:
            r = ai.analyze_image(img, e.is_v1)
            for k in ("face_count", "face_box", "face_center", "smile_score", "animal_prob", "sharpness", "exposure", "quality_score"):
                setattr(e, k, r[k])
        else:
            s, x, _ = sharpness_exposure(img)
            e.sharpness, e.exposure = round(s, 3), round(x, 3)
            e.quality_score = compute_quality_score(s, x, 0, 0, 0, e.is_v1)
        if straighten:
            e.auto_tilt_deg = estimate_horizon_tilt_deg(img)
            e.straighten_deg = e.auto_tilt_deg
    except Exception as ex:
        LOG.warning("Foto non analizzabile %s: %s", path, ex)
        e.include = False
        e.ai_note = f"Errore lettura: {ex}"
    return e


def analyze_video(path: Path, media_dir: Path, ai: Optional[AIAnalyzer], max_dur: float, highlights: bool) -> TimelineEntry:
    meta = probe_video_metadata(path)
    e = TimelineEntry(id=_entry_id(path), kind="video", path=str(path.resolve()), rel_path=str(path.relative_to(media_dir)),
                      lat=meta["lat"], lon=meta["lon"], timestamp_source=meta["source"], has_audio=meta["has_audio"],
                      video_duration=round(meta["duration"], 3), prefix=file_prefix(path), is_v1=is_v1_name(path),
                      device=meta.get("device") or "", gps_accuracy_m=meta.get("gps_accuracy"))
    e.set_dt(meta["local_dt"])
    frame = probe_video_upright_frame(path, min(1.0, meta["duration"] / 2.0))
    if frame is None:
        e.include = False
        e.ai_note = "Video non decodificabile"
        return e
    e.height, e.width = frame.shape[:2]
    e.is_vertical = e.height > e.width * 1.05
    e.dhash = dhash_hex(frame)
    if ai is not None:
        r = ai.analyze_image(frame)
        for k in ("face_count", "face_box", "face_center", "smile_score", "animal_prob", "sharpness", "exposure"):
            setattr(e, k, r[k])
        e.quality_score = round(r["quality_score"] + 0.15, 4)  # i video sono preziosi
    dur = meta["duration"] or 0.0
    e.video_start, e.video_end = 0.0, round(dur, 3)
    if max_dur and dur > max_dur:
        if highlights:
            s, en, _ = find_video_highlight(path, dur, max_dur, (e.width, e.height), ai.faces if ai else None)
            e.video_start, e.video_end = s, en
            e.ai_note = f"Highlight {s:.1f}s–{en:.1f}s di {dur:.0f}s"
        else:
            st = max(0.0, (dur - max_dur) / 2.0)
            e.video_start, e.video_end = round(st, 2), round(st + max_dur, 2)
    e.duration = round(e.video_end - e.video_start, 2)
    return e


def deduplicate_entries(entries: List[TimelineEntry], name_match: str = "strict") -> None:
    """Deduplicazione con priorita' ai video (modifica include/ai_note sul posto)."""
    photos = [e for e in entries if e.kind == "photo" and e.include]
    videos = [e for e in entries if e.kind == "video" and e.include]
    # 1) originale + *_v1 -> tieni la _v1 (solo nella stessa cartella e con dispositivo compatibile)
    by_pref: Dict[Any, List[TimelineEntry]] = defaultdict(list)
    for p in photos:
        by_pref[p.prefix if name_match == "loose" else (entry_folder(p), p.prefix)].append(p)
    for pref, group in by_pref.items():
        v1 = [g for g in group if g.is_v1]
        if v1:
            for g in group:
                if not g.is_v1 and g.include and (name_match == "loose" or same_device(g, v1[0]) is not False):
                    g.include = False
                    g.ai_note = f"Esclusa: esiste la versione {Path(v1[0].path).name}"
    # 2) foto e video della stessa scena -> prediligi il video
    vid_pref: Dict[str, List[TimelineEntry]] = defaultdict(list)
    for v in videos:
        vid_pref[v.prefix].append(v)
    for p in [p for p in photos if p.include]:
        twin = next((v for v in vid_pref.get(p.prefix, []) if name_twin_match(p, v, name_match, 120.0)[0]), None)
        if twin is None and p.dt is not None:
            for v in videos:
                if v.dt is not None and abs((v.dt - p.dt).total_seconds()) <= 15 and hamming_hex(p.dhash, v.dhash) <= 13:
                    twin = v
                    break
        if twin is not None:
            p.include = False
            p.ai_note = f"Esclusa: stessa scena del video {Path(twin.path).name}"
    # 3) raffiche / foto simili entro 120 s -> tieni la migliore
    alive = sorted([p for p in photos if p.include and p.dt is not None], key=lambda e: e.dt)
    for i, a in enumerate(alive):
        if not a.include:
            continue
        for b in alive[i + 1:]:
            if (b.dt - a.dt).total_seconds() > 120:
                break
            if not b.include or hamming_hex(a.dhash, b.dhash) > 9:
                continue
            worse, better = (a, b) if a.quality_score < b.quality_score else (b, a)
            worse.include = False
            worse.ai_note = f"Esclusa: simile a {Path(better.path).name} (qualita' {worse.quality_score:.2f} < {better.quality_score:.2f})"
            if worse is a:
                break


def _accuracy_bucket(acc: Optional[float]) -> int:
    if acc is None or acc <= LocalItalianGeoDB.POI_MAX_ACC_M:
        return 0
    return 1 if acc <= LocalItalianGeoDB.DISTRICT_MAX_ACC_M else 2


def infer_location_from_time(e: TimelineEntry, timed: Sequence[TimelineEntry], same_min: float = 120.0,
                             other_min: float = 20.0) -> Optional[Tuple[TimelineEntry, str]]:
    """Media con GPS da cui dedurre il luogo di `e` (che non ha GPS).

    Priorita': stesso dispositivo (o, se sconosciuto, stessa cartella) entro `same_min` minuti;
    altrimenti qualunque sorgente ma solo entro `other_min` minuti (gli orologi di telefoni diversi
    possono essere sfasati e le persone del gruppo possono essere altrove).
    Se i due media piu' vicini (prima/dopo) sono in luoghi lontani tra loro, si deduce solo se uno dei due
    e' molto piu' vicino nel tempo.
    """
    if e.dt is None or not timed:
        return None
    t = e.dt.timestamp()

    def related(c: TimelineEntry) -> bool:
        dev = same_device(e, c)
        return dev if dev is not None else entry_folder(c) == entry_folder(e)

    for group, limit, label in (([c for c in timed if related(c)], same_min, "stessa sorgente"),
                                (list(timed), other_min, "altra sorgente")):
        if not group or limit <= 0:
            continue
        before = [c for c in group if c.dt.timestamp() <= t]
        after = [c for c in group if c.dt.timestamp() > t]
        b = max(before, key=lambda c: c.dt.timestamp()) if before else None
        a = min(after, key=lambda c: c.dt.timestamp()) if after else None
        cands = [c for c in (b, a) if c is not None and abs(c.dt.timestamp() - t) <= limit * 60]
        if not cands:
            continue
        near = min(cands, key=lambda c: abs(c.dt.timestamp() - t))
        if len(cands) == 2 and haversine_km(b.lat, b.lon, a.lat, a.lon) > 3.0:
            gaps = sorted(abs(c.dt.timestamp() - t) for c in cands)
            if gaps[0] > 0.25 * gaps[1] and gaps[0] > 300:
                continue  # in viaggio tra due luoghi: meglio non indovinare
        if label == "stessa sorgente" and same_device(e, near) is None:
            label = "stessa cartella"
        return near, label
    return None


def geolocate_entries(entries: List[TimelineEntry], geo: LocalItalianGeoDB, infer_same_min: float = 120.0,
                      infer_other_min: float = 20.0, targets: Optional[Sequence[TimelineEntry]] = None) -> None:
    """Assegna i luoghi. Con targets aggiorna solo quegli elementi; gli altri servono per dedurre i luoghi mancanti."""
    todo = entries if targets is None else targets
    cache: Dict[Tuple[float, float, int], Dict[str, str]] = {}
    gps = [e for e in entries if e.has_gps and e.kind != "map"]
    lookups = [e for e in todo if e.has_gps and e.kind != "map"]
    pl = ProgressLogger("Geolocalizzazione", len(lookups))
    for i, e in enumerate(lookups, 1):
        key = (round(e.lat, 4), round(e.lon, 4), _accuracy_bucket(e.gps_accuracy_m))
        if key not in cache:
            try:
                cache[key] = geo.lookup(e.lat, e.lon, accuracy_m=e.gps_accuracy_m)
            except Exception as ex:
                LOG.debug("lookup fallito: %s", ex)
                cache[key] = {"location_name": f"{e.lat:.3f}, {e.lon:.3f}", "city_name": f"{e.lat:.1f}, {e.lon:.1f}", "country": ""}
        r = cache[key]
        if "location_name" not in e.user_edits:
            e.location_name = r["location_name"]
        e.city_name, e.country = r["city_name"], r["country"]
        e.district, e.subdivision = r.get("district", ""), r.get("subdivision", "")
        if e.location_source != "gemello":
            e.location_source = "gps"
        pl.update(i)
    # media senza GPS: luogo dedotto dal media con GPS piu' vicino nel tempo, preferendo la stessa sorgente
    timed = sorted([e for e in gps if e.dt], key=lambda e: e.dt)
    n_inf = 0
    for e in todo:
        if e.has_gps or e.kind == "map" or e.dt is None or not timed:
            continue
        res = infer_location_from_time(e, timed, infer_same_min, infer_other_min)
        if res is None:
            e.location_source = ""
            continue
        near, label = res
        gap = abs((near.dt - e.dt).total_seconds()) / 60.0
        if "location_name" not in e.user_edits:
            e.location_name = near.location_name
        e.city_name, e.country = near.city_name, near.country
        e.district, e.subdivision = near.district, near.subdivision
        e.location_source = "dedotto_tempo"
        e.add_note(f"≈ Luogo dedotto da {Path(near.path).name} ({label}, {gap:.0f} min)")
        n_inf += 1
    if n_inf:
        LOG.info("Luogo dedotto dal tempo per %d media senza GPS (marcati con ≈ nelle note)", n_inf)


def build_stops(entries: Sequence[TimelineEntry], min_items: int) -> List[Dict[str, Any]]:
    """Tappe reali: sequenze di media inclusi con la stessa city_name e almeno min_items elementi."""
    stops: List[Dict[str, Any]] = []
    for e in entries:
        if e.kind == "map" or not e.include or not e.city_name:
            continue
        if stops and stops[-1]["city"] == e.city_name:
            stops[-1]["items"].append(e)
        else:
            stops.append({"city": e.city_name, "country": e.country, "items": [e]})
    real = []
    for s in stops:
        g = [i for i in s["items"] if i.has_gps]
        if len(s["items"]) >= min_items and g:
            s["lat"] = float(np.median([i.lat for i in g]))
            s["lon"] = float(np.median([i.lon for i in g]))
            if real and real[-1]["city"] == s["city"]:
                real[-1]["items"].extend(s["items"])
            else:
                real.append(s)
    return real


def insert_map_entries(entries: List[TimelineEntry], min_items: int, min_km: float) -> List[TimelineEntry]:
    """Inserisce mappe animate solo tra tappe reali distanti almeno min_km."""
    base = [e for e in entries if e.kind != "map"]
    stops = build_stops(base, min_items)
    insert_before: Dict[str, TimelineEntry] = {}
    for a, b in zip(stops, stops[1:]):
        d = haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
        if d < min_km:
            continue
        first = b["items"][0]
        m = TimelineEntry(id="map_" + hashlib.sha1(f"{a['city']}>{b['city']}>{first.id}".encode()).hexdigest()[:10],
                          kind="map", duration=MAP_DUR, include=True, timestamp=first.timestamp,
                          location_name=f"{a['city']} → {b['city']}", city_name=b["city"], country=b["country"],
                          map_from={"name": a["city"], "lat": a["lat"], "lon": a["lon"], "country": a["country"]},
                          map_to={"name": b["city"], "lat": b["lat"], "lon": b["lon"], "country": b["country"]},
                          distance_km=round(d, 1), ai_note=f"Mappa {fmt_km_it(d)}")
        insert_before[first.id] = m
    out: List[TimelineEntry] = []
    for e in base:
        if e.id in insert_before:
            out.append(insert_before[e.id])
        out.append(e)
    return out


def restore_manual_maps(entries: List[TimelineEntry], old_path: Path) -> int:
    """Ri-analisi: rimette le mappe inserite a mano dall'utente nel punto in cui erano (prima dello stesso media).

    Il punto e' l'elemento non-mappa che seguiva la mappa nel manifest precedente; se quel media non c'e' piu'
    si usa il successivo ancora presente, altrimenti la mappa va in fondo. Una mappa automatica nello stesso
    punto viene sostituita da quella dell'utente."""
    if not Path(old_path).exists():
        return 0
    try:
        old = load_manifest(old_path)["entries"]
    except Exception as ex:
        LOG.warning("Manifest precedente non leggibile: %s", ex)
        return 0
    present = {e.path for e in entries if e.kind != "map"}
    before: Dict[Optional[str], List[TimelineEntry]] = {}
    pending: List[TimelineEntry] = []
    for e in old:
        if e.kind == "map":
            if e.map_manual:
                pending.append(e)
        elif pending and e.path in present:
            before.setdefault(e.path, []).extend(pending)
            pending = []
    if pending:
        before[None] = pending
    if not before:
        return 0
    known_ids = {e.id for e in entries}
    out: List[TimelineEntry] = []
    n = 0
    for e in entries:
        if e.kind != "map" and e.path in before:
            while out and out[-1].kind == "map" and not out[-1].map_manual:
                out.pop()  # la mappa dell'utente sostituisce quella automatica nello stesso punto
            for m in before.pop(e.path):
                if m.id not in known_ids:
                    out.append(m)
                    n += 1
        out.append(e)
    for m in before.get(None, []):
        if m.id not in known_ids:
            out.append(m)
            n += 1
    entries[:] = out
    return n


def period_subtitle(dates: Sequence[_dt.datetime]) -> str:
    """Sottotitolo dal periodo del viaggio, es. 'luglio - agosto 2026'."""
    if not dates:
        return ""
    try:
        from babel.dates import get_month_names
        months = get_month_names("wide", context="stand-alone", locale="it")
    except Exception:
        months = {i + 1: m for i, m in enumerate(["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
                                                   "agosto", "settembre", "ottobre", "novembre", "dicembre"])}
    a, b = min(dates), max(dates)
    ma, mb = months[a.month].lower(), months[b.month].lower()
    if (a.year, a.month) == (b.year, b.month):
        return f"{ma} {a.year}"
    if a.year == b.year:
        return f"{ma} - {mb} {a.year}"
    return f"{ma} {a.year} - {mb} {b.year}"


def trip_stats(entries: Sequence[TimelineEntry], min_items: int = 3) -> Dict[str, Any]:
    inc = [e for e in entries if e.include and e.kind in ("photo", "video")]
    gps = sorted([e for e in inc if e.has_gps and e.dt], key=lambda e: e.dt)
    km = 0.0
    for a, b in zip(gps, gps[1:]):
        d = haversine_km(a.lat, a.lon, b.lat, b.lon)
        if d > 0.2:
            km += d
    stops = build_stops(inc, max(1, min_items))
    return {"km": round(km, 1), "stops": len({s["city"] for s in stops}) or len({e.city_name for e in inc if e.city_name}),
            "photos": sum(1 for e in inc if e.kind == "photo"), "videos": sum(1 for e in inc if e.kind == "video")}


# =============================================================================
#  Budget temporale sulla durata della musica
# =============================================================================
def apply_duration_budget(entries: List[TimelineEntry], music_total: float, min_photo: float, max_photo: float,
                          respect_user: bool = True) -> Dict[str, Any]:
    """Assegna la durata delle foto in [min_photo, max_photo] per far coincidere il video con la musica.
    Se ci sono troppe foto, seleziona in modo stratificato (giorno/localita') le migliori."""
    inc = [e for e in entries if e.include]
    photos = [e for e in inc if e.kind == "photo"]
    others = [e for e in inc if e.kind != "photo"]
    fixed = TITLE_DUR + END_DUR + sum(max(0.5, e.duration or (MAP_DUR if e.kind == "map" else 3.0)) for e in others)
    info = {"music_total": round(music_total, 2), "photos_before": len(photos), "per_photo": 0.0, "dropped": 0}
    if not photos:
        return info
    if music_total <= 0:
        for p in photos:
            if not (respect_user and "duration" in p.user_edits):
                p.duration = round((min_photo + max_photo) / 2.0, 2)
        info["per_photo"] = (min_photo + max_photo) / 2.0
        return info
    tr = TRANSITION_DUR
    n_other_segments = len(others) + 2

    def per_photo(n: int) -> float:
        total_segments = n + n_other_segments
        return (music_total - fixed + (total_segments - 1) * tr) / max(1, n)

    n = len(photos)
    per = per_photo(n)
    if per < min_photo:
        n_keep = int(math.floor((music_total - fixed + (n_other_segments - 1) * tr) / (min_photo - tr)))
        n_keep = max(1, min(n, n_keep))
        keep = stratified_select(photos, n_keep)
        for p in photos:
            if p not in keep and not (respect_user and "include" in p.user_edits):
                p.include = False
                p.ai_note = "Esclusa: budget musica (selezione stratificata per giorno/località)"
                info["dropped"] += 1
        photos = [p for p in photos if p.include]
        per = per_photo(len(photos))
    per = float(np.clip(per, min_photo, max_photo))
    for p in photos:
        if not (respect_user and "duration" in p.user_edits):
            p.duration = round(per, 2)
    info["per_photo"] = round(per, 2)
    info["photos_after"] = len(photos)
    return info


def stratified_select(photos: Sequence[TimelineEntry], n_keep: int) -> List[TimelineEntry]:
    strata: Dict[Tuple[str, str], List[TimelineEntry]] = defaultdict(list)
    for p in photos:
        day = p.dt.strftime("%Y-%m-%d") if p.dt else "?"
        strata[(day, p.city_name or "?")].append(p)
    forced = [p for p in photos if "include" in p.user_edits and p.include]
    total = len(photos)
    alloc: Dict[Tuple[str, str], int] = {}
    rema = []
    for k, g in strata.items():
        exact = n_keep * len(g) / total
        alloc[k] = max(1 if n_keep >= len(strata) else 0, int(math.floor(exact)))
        rema.append((exact - math.floor(exact), k))
    diff = n_keep - sum(alloc.values())
    for _, k in sorted(rema, reverse=True):
        if diff <= 0:
            break
        if alloc[k] < len(strata[k]):
            alloc[k] += 1
            diff -= 1
    while sum(alloc.values()) > n_keep:  # troppi strati: togli dai piu' grandi
        k = max(alloc, key=lambda kk: alloc[kk])
        alloc[k] -= 1
    keep: List[TimelineEntry] = list(forced)
    for k, g in strata.items():
        best = sorted(g, key=lambda p: -p.quality_score)
        for p in best:
            if sum(1 for q in keep if q in g) >= alloc[k]:
                break
            if p not in keep:
                keep.append(p)
    return keep


# =============================================================================
#  Manifest JSON
# =============================================================================
MANIFEST_OPTION_KEYS = ("recursive", "include_raw", "min_photo_dur", "max_photo_dur", "max_video_dur", "highlights", "keep_duplicates", "straighten",
                        "fix_anomalies", "offline", "name_match", "infer_location_min", "infer_location_other_min", "map", "map_min_items", "map_min_km", "vertical_bg", "vertical_crop", "place_detail", "video_sharpness",
                        "trim_silence", "beat_sync", "chapters", "fps", "resolution", "output_format", "preset", "cpu", "video_audio",
                        "duck_level")


def options_from_args(args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "recursive": not getattr(args, "no_recursive", False), "include_raw": bool(getattr(args, "include_raw", False)),
        "min_photo_dur": args.min_photo_dur, "max_photo_dur": args.max_photo_dur, "max_video_dur": args.max_video_dur,
        "highlights": not args.no_highlights, "keep_duplicates": args.keep_duplicates, "straighten": not args.no_straighten,
        "fix_anomalies": not args.no_fix_anomalies, "offline": args.offline, "name_match": args.name_match,
        "infer_location_min": args.infer_location_min, "infer_location_other_min": args.infer_location_other_min,
        "map": not args.no_map,
        "map_min_items": args.map_min_items, "map_min_km": args.map_min_km, "vertical_bg": args.vertical_bg,
        "place_detail": getattr(args, "place_detail", "localita"), "video_sharpness": getattr(args, "video_sharpness", "normale"),
        "vertical_crop": args.vertical_crop, "trim_silence": not args.no_trim_silence, "beat_sync": not args.no_beat_sync,
        "chapters": not args.no_chapters, "fps": args.fps, "resolution": args.resolution,
        "output_format": getattr(args, "output_format", ""), "preset": args.preset,
        "cpu": args.cpu, "video_audio": not args.no_video_audio, "duck_level": args.duck_level,
    }


def apply_options_to_args(args: argparse.Namespace, opts: Mapping[str, Any], parser: argparse.ArgumentParser) -> None:
    """Applica le opzioni del manifest solo dove l'utente non ha passato un valore esplicito da CLI."""
    inv = {"highlights": "no_highlights", "straighten": "no_straighten", "fix_anomalies": "no_fix_anomalies", "map": "no_map",
           "trim_silence": "no_trim_silence", "beat_sync": "no_beat_sync", "chapters": "no_chapters", "video_audio": "no_video_audio",
           "recursive": "no_recursive"}
    cli_resolution = args.resolution != parser.get_default("resolution")
    for k, v in (opts or {}).items():
        if k in inv:
            dest, val = inv[k], not bool(v)
        else:
            dest, val = k, v
        if not hasattr(args, dest):
            continue
        if dest == "output_format" and (val not in OUTPUT_FORMATS or cli_resolution):
            continue  # valore sconosciuto, oppure --resolution scelto da CLI: vince sul formato salvato
        if getattr(args, dest) == parser.get_default(dest):
            setattr(args, dest, val)


def export_manifest(path: Path, entries: Sequence[TimelineEntry], args: argparse.Namespace, music: Sequence[Dict[str, Any]],
                    extra: Optional[Dict[str, Any]] = None) -> None:
    data = {
        "app": APP_NAME, "version": MANIFEST_VERSION, "created": dt_to_iso(_dt.datetime.now()),
        "media_dir": str(Path(args.media_dir).resolve()) if args.media_dir else "",
        "music_dir": str(Path(args.music_dir).resolve()) if args.music_dir else "",
        "output": str(Path(args.output).resolve()) if args.output else "",
        "title": args.title or "", "subtitle": args.subtitle or "",
        "options": options_from_args(args), "music": list(music), "stats": trip_stats(entries, args.map_min_items),
        "entries": [e.to_dict() for e in entries],
    }
    if extra:
        data.update(extra)
    path = Path(path)
    write_manifest_json(path, data)
    LOG.info("Manifest salvato: %s (%d elementi)", path, len(entries))


def load_manifest(path: Path) -> Dict[str, Any]:
    data = read_manifest_json(Path(path))
    data["entries"] = [TimelineEntry.from_dict(d) for d in data.get("entries", [])]
    return data


TIMELINE_EDITS = ("include", "duration", "note", "filter_override")  # scelte di montaggio, non correzioni al singolo media


def merge_user_edits(new_entries: List[TimelineEntry], old_path: Path, skip: Sequence[str] = ()) -> int:
    """Conserva le modifiche dell'utente (campi elencati in user_edits, tranne skip) dal manifest precedente."""
    if not Path(old_path).exists():
        return 0
    try:
        old = {e.path: e for e in load_manifest(old_path)["entries"] if e.kind != "map"}
        old_maps = {e.id: e for e in load_manifest(old_path)["entries"] if e.kind == "map"}
    except Exception as ex:
        LOG.warning("Manifest precedente non leggibile: %s", ex)
        return 0
    n = 0
    for e in new_entries:
        o = old.get(e.path) if e.kind != "map" else old_maps.get(e.id)
        edits = [f for f in o.user_edits if f not in skip] if o is not None else []
        if not edits:
            continue
        for f in edits:
            if hasattr(e, f):
                setattr(e, f, getattr(o, f))
        e.user_edits = edits
        if "include" in edits:
            e.note = o.note
        n += 1
    return n


# =============================================================================
#  Audio: MP3, rimozione silenzi, normalizzazione, beat-sync, ducking
# =============================================================================
def list_music_files(music_dir: Optional[str]) -> List[Path]:
    if not music_dir:
        return []
    p = Path(music_dir)
    if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
        return [p]
    if not p.is_dir():
        return []
    return sorted([f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in AUDIO_EXTS
                   and not any(part.startswith(".") for part in f.relative_to(p).parts)],
                  key=lambda f: str(f).lower())


def probe_audio_duration(path: Path) -> float:
    try:
        res = run_ffmpeg(["-i", str(path)], timeout=30)
        m = _RE_DURATION.search(res.stderr.decode("utf-8", errors="replace"))
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def detect_audio_trim_bounds(samples: np.ndarray, sr: int = AUDIO_SR, window_s: float = 0.05,
                             scan_s: float = 30.0, threshold_db: float = -45.0, rel_db: float = -38.0,
                             pad_s: float = 0.05) -> Tuple[float, float]:
    """Trova inizio/fine del contenuto non silenzioso (finestre RMS 50 ms su testa/coda di 30 s).

    Una finestra e' "silenzio" se RMS < max(threshold_db assoluto, picco RMS + rel_db). Ritorna (start_s, end_s).
    """
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1)
    n = len(x)
    total = n / float(sr)
    if n == 0:
        return 0.0, 0.0
    win = max(1, int(sr * window_s))
    nwin = n // win
    if nwin < 2:
        return 0.0, total
    frames = x[: nwin * win].reshape(nwin, win)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-12)
    peak = float(np.percentile(db, 99))
    thr = max(threshold_db, peak + rel_db)
    loud = db > thr
    scan_w = max(1, int(scan_s / window_s))
    head = loud[: min(nwin, scan_w)]
    tail = loud[max(0, nwin - scan_w):]
    if head.any():
        start_w = int(np.argmax(head))
    else:
        start_w = 0 if loud.any() else 0
    if tail.any():
        end_w = max(0, nwin - scan_w) + int(len(tail) - 1 - np.argmax(tail[::-1])) + 1
    else:
        end_w = nwin
    start = max(0.0, start_w * window_s - pad_s)
    end = min(total, end_w * window_s + pad_s)
    if end - start < 1.0:
        return 0.0, total
    return round(start, 3), round(end, 3)


def rms_normalize(x: np.ndarray, target_db: float = -16.0, max_peak: float = 0.97) -> np.ndarray:
    if x.size == 0:
        return x
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)) + 1e-9)
    gain = 10 ** (target_db / 20.0) / rms
    peak = float(np.max(np.abs(x))) * gain
    if peak > max_peak:
        gain *= max_peak / peak
    return (x * gain).astype(np.float32)


def load_music_tracks(files: Sequence[Path], trim: bool = True) -> List[Dict[str, Any]]:
    tracks = []
    for f in files:
        arr = extract_audio_array(f)
        if arr is None or len(arr) < AUDIO_SR:
            LOG.warning("MP3 non leggibile o troppo corto: %s", f)
            continue
        full = len(arr) / AUDIO_SR
        s, e = detect_audio_trim_bounds(arr) if trim else (0.0, full)
        arr = arr[int(s * AUDIO_SR):int(e * AUDIO_SR)]
        if trim and (s > 0.05 or full - e > 0.05):
            LOG.info("MP3 %s: rimossi silenzi %.2fs iniziali e %.2fs finali", f.name, s, full - e)
        tracks.append({"path": str(f), "name": f.name, "duration": round(len(arr) / AUDIO_SR, 3), "trim_start": s,
                       "trim_end": e, "full_duration": round(full, 3), "samples": rms_normalize(arr)})
    return tracks


def music_total_duration(tracks: Sequence[Mapping[str, Any]], crossfade: float = MUSIC_CROSSFADE) -> float:
    if not tracks:
        return 0.0
    return sum(t["duration"] for t in tracks) - crossfade * (len(tracks) - 1)


def quick_music_total(files: Sequence[Path], crossfade: float = MUSIC_CROSSFADE) -> float:
    """Durata totale veloce (senza decodifica) per web app / anteprima."""
    durs = [probe_audio_duration(f) for f in files]
    durs = [d for d in durs if d > 0]
    return sum(durs) - crossfade * max(0, len(durs) - 1) if durs else 0.0


def detect_bass_beats(mono: np.ndarray, sr: int = AUDIO_SR, hop_s: float = 0.0116, win_s: float = 2.0, k: float = 2.2,
                      min_gap_s: float = 0.25) -> np.ndarray:
    """Beat sui bassi (< 150 Hz) con soglia adattiva locale mediana + k*MAD. Ritorna i tempi (s)."""
    if mono.size < sr:
        return np.array([])
    try:
        from scipy.signal import butter, sosfiltfilt
        sos = butter(4, 150, btype="lowpass", fs=sr, output="sos")
        dec = 8
        bass = sosfiltfilt(sos, mono.astype(np.float64))[::dec]
        sr2 = sr / dec
    except Exception:
        bass, sr2 = mono.astype(np.float64), float(sr)
    hop = max(1, int(sr2 * hop_s))
    n = len(bass) // hop
    if n < 10:
        return np.array([])
    env = np.sqrt(np.mean(bass[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    loge = np.log(env + 1e-6)
    nov = np.maximum(0.0, np.diff(loge, prepend=loge[0]))
    w = max(3, int(win_s / hop_s))
    from scipy.ndimage import median_filter
    med = median_filter(nov, size=w, mode="nearest")
    mad = median_filter(np.abs(nov - med), size=w, mode="nearest")
    thr = med + k * (mad + 1e-6)
    peaks = []
    last = -1e9
    gap = int(min_gap_s / hop_s)
    for i in range(1, n - 1):
        if nov[i] > thr[i] and nov[i] >= nov[i - 1] and nov[i] >= nov[i + 1] and i - last >= gap:
            peaks.append(i)
            last = i
    return np.array(peaks, dtype=np.float64) * hop / sr2


def build_music_timeline(tracks: Sequence[Dict[str, Any]], crossfade: float = MUSIC_CROSSFADE) -> List[Tuple[float, Dict[str, Any]]]:
    out, t = [], 0.0
    for i, tr in enumerate(tracks):
        out.append((t, tr))
        t += tr["duration"] - (crossfade if i < len(tracks) - 1 else 0.0)
    return out


def music_mixdown(tracks: Sequence[Dict[str, Any]], total: float, crossfade: float = MUSIC_CROSSFADE) -> np.ndarray:
    """Mix della playlist (per beat detection): crossfade 1.5s; se serve, la ripete fino a total."""
    n = int(total * AUDIO_SR) + 1
    out = np.zeros((n, 2), np.float32)
    if not tracks:
        return out
    t0 = 0.0
    loop = 0
    while t0 < total and loop < 50:
        for st, tr in build_music_timeline(tracks, crossfade):
            s = int((t0 + st) * AUDIO_SR)
            if s >= n:
                break
            a = faded_track(tr["samples"], crossfade, crossfade)
            e = min(n, s + len(a))
            out[s:e] += a[: e - s]
        t0 += music_total_duration(tracks, crossfade) - crossfade
        loop += 1
    return out


def faded_track(a: np.ndarray, fade_in: float, fade_out: float) -> np.ndarray:
    a = a.copy()
    fi, fo = int(fade_in * AUDIO_SR), int(fade_out * AUDIO_SR)
    if fi > 0 and len(a) > fi:
        a[:fi] *= np.linspace(0, 1, fi, dtype=np.float32)[:, None]
    if fo > 0 and len(a) > fo:
        a[-fo:] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None]
    return a


def duck_envelope(times: np.ndarray, intervals: Sequence[Tuple[float, float]], level: float, ramp: float = 0.6) -> np.ndarray:
    """Inviluppo di ducking fluido (rampa coseno) sugli intervalli dei video con audio proprio."""
    g = np.ones_like(times, dtype=np.float32)
    for s, e in intervals:
        if e - s <= 0.1:
            continue
        r = min(ramp, (e - s) / 3.0)
        d = np.ones_like(times, dtype=np.float32)
        inside = (times >= s + r) & (times <= e - r)
        d[inside] = level
        up = (times > s - 0.0) & (times < s + r)
        d[up] = 1 - (1 - level) * (0.5 - 0.5 * np.cos(np.pi * (times[up] - s) / r))
        dn = (times > e - r) & (times < e)
        d[dn] = level + (1 - level) * (0.5 - 0.5 * np.cos(np.pi * (times[dn] - (e - r)) / r))
        g = np.minimum(g, d)
    return g


def build_audio_clip(tracks: Sequence[Dict[str, Any]], total: float, video_audio: Sequence[Tuple[float, np.ndarray]],
                     duck_level: float = 0.3, crossfade: float = MUSIC_CROSSFADE, end_fade: float = 2.5):
    """CompositeAudioClip: brani MP3 in crossfade 1.5s (con ducking) + audio dei video. Fade-out finale."""
    from moviepy import AudioArrayClip, CompositeAudioClip
    clips = []
    duck_iv = [(s, s + len(a) / AUDIO_SR) for s, a in video_audio]
    if tracks:
        mtot = music_total_duration(tracks, crossfade)
        offset, loop = 0.0, 0
        while offset < total and loop < 50:
            for st, tr in build_music_timeline(tracks, crossfade):
                start = offset + st
                if start >= total:
                    break
                a = faded_track(tr["samples"], crossfade if (start > 0) else 0.3, crossfade)
                a = a[: max(1, int((total - start) * AUDIO_SR))]
                tt = start + np.arange(len(a), dtype=np.float64) / AUDIO_SR
                env = duck_envelope(tt, duck_iv, duck_level)
                rem = total - tt  # fade-out sull'ultimo brano / fine video
                fade = np.clip(rem / end_fade, 0, 1).astype(np.float32)
                a = a * (env * fade)[:, None]
                clips.append(AudioArrayClip(a.astype(np.float32), fps=AUDIO_SR).with_start(start))
            offset += mtot - crossfade
            loop += 1
            if offset >= total:
                break
    for s, a in video_audio:
        if a is None or len(a) < 10:
            continue
        b = faded_track(a, 0.15, 0.25)
        clips.append(AudioArrayClip(b.astype(np.float32), fps=AUDIO_SR).with_start(s))
    if not clips:
        clips = [AudioArrayClip(np.zeros((int(total * AUDIO_SR) + 1, 2), np.float32), fps=AUDIO_SR)]
    comp = CompositeAudioClip(clips).with_duration(total)
    return comp


def audio_clip_to_array(clip, total: float, chunk_s: float = 10.0) -> np.ndarray:
    n = int(total * AUDIO_SR)
    out = np.zeros((n, 2), np.float32)
    step = int(chunk_s * AUDIO_SR)
    for s in range(0, n, step):
        e = min(n, s + step)
        tt = np.arange(s, e, dtype=np.float64) / AUDIO_SR
        fr = np.asarray(clip.get_frame(tt), dtype=np.float32)
        if fr.ndim == 1:
            fr = np.repeat(fr[:, None], 2, axis=1)
        out[s:e] = fr[:, :2]
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > 0.98:  # limiter morbido anti-clipping
        out = np.tanh(out / peak * 1.2) / np.tanh(1.2) * 0.98
    return out


def write_wav(path: Path, samples: np.ndarray, sr: int = AUDIO_SR) -> None:
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim == 1:
        x = x[:, None]
    pcm = (np.clip(x, -1, 1) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(x.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


# =============================================================================
#  Grafica: overlay luogo/data, pin vettoriale, slide iniziale/finale
# =============================================================================
def draw_pin_icon(size: int, color=(255, 92, 92, 255)) -> Image.Image:
    """Pin di localizzazione vettoriale antialiasato (supersampling 4x)."""
    s = size * 4
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    r = s * 0.30
    cx, cy = s / 2, s * 0.36
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
    d.polygon([(cx - r * 0.86, cy + r * 0.5), (cx + r * 0.86, cy + r * 0.5), (cx, s * 0.95)], fill=color)
    ri = r * 0.42
    d.ellipse([cx - ri, cy - ri, cx + ri, cy + ri], fill=(255, 255, 255, 255))
    return im.resize((size, size), Image.LANCZOS)


def px_scale(H: int) -> float:
    """Fattore per le misure fisse in pixel (pensate per 1080p) nei formati piu' grandi."""
    return max(1.0, H / 1080.0)


def cache_slots(n: int, W: int, H: int) -> int:
    """Elementi in cache a parita' di memoria: n fino a 1080p, in proporzione meno a 2K e 4K."""
    return max(4, min(n, n * 1920 * 1080 // max(1, W * H)))


class OverlayCache:
    """Fascia inferiore (RGBA) con pin + location_name a sinistra e data/ora a destra."""

    def __init__(self, W: int, H: int):
        self.W, self.H = W, H
        self.h = max(40, int(H * 0.115))
        self.cache: "OrderedDict[Tuple[str, str], Tuple[np.ndarray, np.ndarray]]" = OrderedDict()

    def get(self, location: str, when: str) -> Tuple[np.ndarray, np.ndarray]:
        key = (location, when)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        W, h = self.W, self.h
        grad = np.linspace(0.0, 0.62, h, dtype=np.float32) ** 1.3
        alpha = np.repeat(grad[:, None], W, axis=1)
        im = Image.new("RGBA", (W, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        fs = max(14, int(h * 0.30))
        margin = int(W * 0.025)
        base_y = h - int(h * 0.22)
        # stesso font, corpo, colore e linea di base per localita' e data/ora
        size, color, shadow = int(fs * 0.92), (245, 245, 245, 255), (0, 0, 0, 160)
        sh = round(2 * px_scale(self.H))
        font = get_font(size)
        line_y = base_y - text_size(d, "00/00/0000  00:00", font)[1] + font.getmetrics()[0]
        dw = text_size(d, when, font)[0] if when else 0

        def put(x: int, text: str, f) -> None:
            d.text((x + sh, line_y + sh), text, font=f, fill=shadow, anchor="ls")
            d.text((x, line_y), text, font=f, fill=color, anchor="ls")

        if when:
            put(W - margin - dw, when, font)
        if location:
            pin = draw_pin_icon(int(fs * 1.25))
            avail = W - 2 * margin - dw - pin.width - int(W * 0.05)
            loc_font = fit_text(d, location, avail, size, min_size=max(12, fs // 2))  # si riduce solo se non ci sta
            px = margin
            py = base_y - pin.height + int(pin.height * 0.08)
            im.alpha_composite(pin, (px, max(0, py)))
            put(px + pin.width + int(fs * 0.35), ellipsize(d, location, loc_font, avail), loc_font)
        arr = np.asarray(im, dtype=np.float32)
        a_txt = arr[:, :, 3] / 255.0
        a = np.clip(alpha + a_txt * (1 - alpha), 0, 1)
        rgb = (arr[:, :, :3] * a_txt[..., None]) / np.maximum(a[..., None], 1e-4)
        res = (rgb.astype(np.float32), a[..., None].astype(np.float32))
        self.cache[key] = res
        if len(self.cache) > cache_slots(64, self.W, self.H):
            self.cache.popitem(last=False)
        return res

    def apply(self, frame: np.ndarray, location: str, when: str) -> np.ndarray:
        if not location and not when:
            return frame
        rgb, a = self.get(location, when)
        out = frame if frame.flags.writeable else frame.copy()
        strip = out[self.H - self.h:].astype(np.float32)  # blending NumPy solo sulla fascia inferiore
        out[self.H - self.h:] = (strip * (1 - a) + rgb * a).astype(np.uint8)
        return out


def text_layer(W: int, H: int, lines: Sequence[Tuple[str, int, bool, Tuple[int, int, int]]], gap: float = 0.35) -> np.ndarray:
    """Layer RGBA centrato con piu' righe di testo (testo, size, bold, colore)."""
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    fonts, sizes = [], []
    for text, size, bold, _c in lines:
        f = fit_text(d, text, int(W * 0.86), size, bold, min_size=max(12, size // 3))
        fonts.append(f)
        sizes.append(text_size(d, text, f))
    total_h = sum(s[1] for s in sizes) + sum(int(l[1] * gap) for l in lines[:-1])
    y = (H - total_h) // 2
    for (text, size, bold, color), f, (tw, th) in zip(lines, fonts, sizes):
        d.text(((W - tw) // 2, y - d.textbbox((0, 0), text, font=f)[1]), text, font=f, fill=color + (255,))
        y += th + int(size * gap)
    return np.asarray(im, dtype=np.uint8).copy()


# =============================================================================
#  Segmenti della timeline
# =============================================================================
class Segment:
    kind = "base"

    def __init__(self, duration: float, entry: Optional[TimelineEntry] = None):
        self.duration = float(duration)
        self.entry = entry
        self.start = 0.0
        self.beat_flexible = True
        self.min_dur, self.max_dur = 1.0, 60.0

    def frame(self, t: float) -> np.ndarray:  # pragma: no cover - interfaccia
        raise NotImplementedError

    def release(self) -> None:
        pass


class SlideSegment(Segment):
    kind = "slide"

    def __init__(self, W: int, H: int, duration: float, lines, fade_in: float = 1.2, fade_out: float = 0.0):
        super().__init__(duration)
        self.W, self.H = W, H
        layer = text_layer(W, H, lines)
        self.rgb = layer[:, :, :3].astype(np.float32)
        self.a = layer[:, :, 3:4].astype(np.float32) / 255.0
        self.fade_in, self.fade_out = fade_in, fade_out
        self.cache: Dict[int, np.ndarray] = {}
        self.min_dur, self.max_dur = duration * 0.8, duration * 1.2

    def frame(self, t: float) -> np.ndarray:
        k = 1.0
        if self.fade_in > 0:
            k = min(k, ease_sin(t / self.fade_in))
        if self.fade_out > 0:
            k = min(k, ease_sin((self.duration - t) / self.fade_out))
        q = int(round(k * 50))
        if q not in self.cache:
            self.cache[q] = (self.rgb * self.a * (q / 50.0)).astype(np.uint8)
            if len(self.cache) > cache_slots(60, self.W, self.H):
                self.cache.pop(next(iter(self.cache)))
        return self.cache[q]

    def release(self) -> None:
        self.cache.clear()


def make_background(img: np.ndarray, W: int, H: int, mode: str) -> np.ndarray:
    if mode == "black":
        return np.zeros((H, W, 3), np.uint8)
    if mode == "blur":
        h, w = img.shape[:2]
        s = max(W / w, H / h)
        small_w, small_h = max(2, int(w * s / 8)), max(2, int(h * s / 8))
        sm = cv2.resize(img, (small_w, small_h), interpolation=cv2.INTER_AREA)
        sm = cv2.GaussianBlur(sm, (0, 0), 4 * px_scale(H))
        big = cv2.resize(sm, (int(w * s) + 2, int(h * s) + 2), interpolation=cv2.INTER_LINEAR)
        y0, x0 = (big.shape[0] - H) // 2, (big.shape[1] - W) // 2
        return (big[y0:y0 + H, x0:x0 + W].astype(np.float32) * 0.45).astype(np.uint8)
    # dark: gradiente radiale scuro
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.sqrt(((xx - W / 2) / W) ** 2 + ((yy - H / 2) / H) ** 2)
    v = np.clip(34 - r * 40, 10, 34)
    return np.dstack([v * 0.95, v * 0.97, v * 1.08]).astype(np.uint8)


class PhotoSegment(Segment):
    kind = "photo"

    def __init__(self, entry: TimelineEntry, W: int, H: int, index: int, opts: Mapping[str, Any], overlay: OverlayCache,
                 media_dir: Optional[str]):
        super().__init__(entry.duration or 4.0, entry)
        self.W, self.H, self.index, self.opts, self.overlay = W, H, index, opts, overlay
        self.media_dir = media_dir
        self.src: Optional[np.ndarray] = None
        self.min_dur, self.max_dur = float(opts.get("min_photo_dur", 3.0)), float(opts.get("max_photo_dur", 5.0))
        d = entry.dt
        self.when = d.strftime("%d/%m/%Y  %H:%M") if d else ""

    def prepare(self) -> None:
        if self.src is not None:
            return
        e = self.entry
        try:
            img = load_image_rgb(e.resolved_path(self.media_dir), max_side=int(max(self.W, self.H) * 1.45))
        except Exception as ex:
            LOG.warning("Foto non caricabile %s: %s", e.path, ex)
            img = np.zeros((self.H, self.W, 3), np.uint8)
        img, fc, fb = apply_photo_edits_and_enhance(img, e, e.face_center, e.face_box, is_v1=e.is_v1,
                                                    straighten=bool(self.opts.get("straighten", True)))
        ih, iw = img.shape[:2]
        W, H = self.W, self.H
        frame_ar = W / H
        img_ar = iw / ih
        # Solo le foto verticali (ritratto) restano intere su sfondo; orizzontali e quadrate (4:3, 3:2, 1:1...)
        # vengono ritagliate a riempire il fotogramma 16:9, centrando il taglio sui volti quando ci sono.
        self.vertical_mode = img_ar < min(1.0, frame_ar * 0.82)
        if self.vertical_mode:
            # foto verticale centrata su sfondo configurabile (senza bordo)
            cw, ch = int(W * 1.05), int(H * 1.05)
            bg = make_background(img, cw, ch, str(self.opts.get("vertical_bg", "blur")))
            fh = int(ch * 0.93)
            fw = max(2, int(fh * img_ar))
            fg = cv2.resize(img, (fw, fh), interpolation=cv2.INTER_AREA)
            x0, y0 = (cw - fw) // 2, (ch - fh) // 2
            bg[y0:y0 + fh, x0:x0 + fw] = fg
            self.src = bg
            vw0 = cw / 1.05
            c = (cw / 2.0, ch / 2.0)
            if self.index % 2 == 0:
                self.kb = ((c, vw0 * 1.0), (c, vw0 / 1.04))
            else:
                self.kb = ((c, vw0 / 1.04), (c, vw0 * 1.0))
        else:
            self.src = img
            self.kb = self._plan_landscape(iw, ih, fc, fb)

    def _clamp_center(self, cx: float, cy: float, vw: float, iw: int, ih: int) -> Tuple[float, float]:
        vh = vw * self.H / self.W
        cx = min(max(cx, vw / 2.0), iw - vw / 2.0)
        cy = min(max(cy, vh / 2.0), ih - vh / 2.0)
        return cx, cy

    def _plan_landscape(self, iw: int, ih: int, fc, fb):
        ar = self.W / self.H
        vw0 = min(iw, ih * ar)
        center = self._clamp_center(iw / 2.0, ih / 2.0, vw0, iw, ih)
        if fc is not None and fb is not None:
            # zoom-in dolce sui volti con safe-frame clamping (mai tagliare le teste)
            fx, fy = fc[0] * iw, fc[1] * ih
            bx, by, bw, bh = fb[0] * iw, fb[1] * ih, fb[2] * iw, fb[3] * ih
            by_top = max(0.0, by - bh * 0.35)  # capelli/fronte
            bh_ext = (by + bh) - by_top
            # inquadratura iniziale (a pieno ritaglio 16:9) centrata sui volti: se il taglio e' verticale
            # (foto 4:3, 3:2, quadrate) si privilegia la parte alta del box, cosi' le teste restano dentro
            vh0 = vw0 / ar
            sy = (by_top + by + bh) / 2.0 if bh_ext <= vh0 * 0.92 else by_top + vh0 * 0.46
            start_c = self._clamp_center(fx, sy, vw0, iw, ih)
            for z in np.linspace(1.18, 1.0, 10):
                vw = vw0 / z
                vh = vw / ar
                if bw * 1.25 > vw or bh_ext * 1.25 > vh:
                    continue
                cx, cy = self._clamp_center(fx, fy + vh * 0.06, vw, iw, ih)
                inside = (bx >= cx - vw / 2 + 2 and bx + bw <= cx + vw / 2 - 2 and
                          by_top >= cy - vh / 2 + 2 and by + bh <= cy + vh / 2 - 2)
                if inside:
                    return ((start_c, vw0), ((cx, cy), vw))
            return ((start_c, vw0), (start_c, vw0 / 1.03))
        mode = self.index % 3
        if mode == 0:  # zoom-out
            return ((center, vw0 / 1.15), (center, vw0))
        if mode == 1 and iw > vw0 * 1.06 or (mode == 1 and ih > vw0 / ar * 1.06):  # pan leggero
            vw = vw0 / 1.08
            a = self._clamp_center(0, ih / 2.0, vw, iw, ih) if iw / ih >= ar else self._clamp_center(iw / 2.0, 0, vw, iw, ih)
            b = self._clamp_center(iw, ih / 2.0, vw, iw, ih) if iw / ih >= ar else self._clamp_center(iw / 2.0, ih, vw, iw, ih)
            if (self.index // 3) % 2:
                a, b = b, a
            return ((a, vw), (b, vw))
        if mode == 1:
            vw = vw0 / 1.10
            return ((self._clamp_center(iw * 0.45, ih / 2, vw, iw, ih), vw), (self._clamp_center(iw * 0.55, ih / 2, vw, iw, ih), vw))
        return ((center, vw0), (center, vw0 / 1.12))  # zoom-in leggero

    def frame(self, t: float) -> np.ndarray:
        self.prepare()
        assert self.src is not None
        (c0, w0), (c1, w1) = self.kb
        u = ease_sin(t / max(0.01, self.duration))
        vw = w0 + (w1 - w0) * u
        cx = c0[0] + (c1[0] - c0[0]) * u
        cy = c0[1] + (c1[1] - c0[1]) * u
        vh = vw * self.H / self.W
        s = self.W / vw
        M = np.array([[s, 0, -(cx - vw / 2.0) * s], [0, s, -(cy - vh / 2.0) * s]], dtype=np.float64)
        interp = cv2.INTER_AREA if s < 0.6 else cv2.INTER_LINEAR
        out = cv2.warpAffine(self.src, M, (self.W, self.H), flags=interp, borderMode=cv2.BORDER_REPLICATE)
        return self.overlay.apply(out, getattr(self.entry, "display_place", None) or self.entry.location_name, self.when)

    def release(self) -> None:
        self.src = None


class VideoSegment(Segment):
    kind = "video"

    def __init__(self, entry: TimelineEntry, W: int, H: int, fps: float, opts: Mapping[str, Any], overlay: OverlayCache,
                 pool: VideoReaderPool, media_dir: Optional[str]):
        avail = max(0.5, (entry.video_duration or entry.video_end) - entry.video_start)
        dur = entry.duration if entry.duration > 0 else (entry.video_end - entry.video_start)
        super().__init__(min(dur, avail), entry)
        self.W, self.H, self.fps, self.opts, self.overlay, self.pool = W, H, fps, opts, overlay, pool
        self.path = entry.resolved_path(media_dir)
        self.beat_flexible = False
        self.min_dur, self.max_dur = max(1.0, self.duration * 0.85), self.duration
        d = entry.dt
        self.when = d.strftime("%d/%m/%Y  %H:%M") if d else ""
        self.bg_static: Optional[np.ndarray] = None
        self._layout()

    def _layout(self) -> None:
        e, W, H = self.entry, self.W, self.H
        vw, vh = max(2, e.width), max(2, e.height)
        vertical, face_center = e.is_vertical, e.face_center
        if e.rotate_deg:  # rotazione scelta dall'utente
            if e.rotate_deg in (90, 270):
                vw, vh = vh, vw
                vertical = vh > vw * 1.05
            face_center, _ = transform_face_coords_for_rot(e.face_center, None, e.rotate_deg)
        self.src = (vw, vh)
        frame_ar = W / H
        ar = vw / vh
        self.crop = None
        self.compose = False
        if vertical or ar < frame_ar * 0.82:
            vc = float(np.clip(self.opts.get("vertical_crop", 0.12), 0.0, 0.4))
            ch = int(vh * (1 - vc)) // 2 * 2
            cy_face = (face_center[1] if face_center else 0.5) * vh
            y0 = int(np.clip(cy_face - ch / 2, 0, vh - ch))
            self.crop = (0, y0, vw - vw % 2, ch)
            oh = H
            ow = max(2, int(round(vw * oh / ch / 2)) * 2)
            self.out = (min(ow, W), oh)
            self.compose = True
        elif abs(ar - frame_ar) / frame_ar <= 0.12:
            if ar > frame_ar:  # leggermente piu' largo: ritaglia ai lati
                cw = int(vh * frame_ar) // 2 * 2
                self.crop = ((vw - cw) // 2, 0, cw, vh - vh % 2)
            else:
                ch = int(vw / frame_ar) // 2 * 2
                self.crop = (0, (vh - ch) // 2, vw - vw % 2, ch)
            self.out = (W, H)
        else:
            s = min(W / vw, H / vh)
            self.out = (max(2, int(vw * s) // 2 * 2), max(2, int(vh * s) // 2 * 2))
            self.compose = True
        if self.compose and str(self.opts.get("vertical_bg", "blur")) != "blur":
            self.bg_static = make_background(np.zeros((8, 8, 3), np.uint8), W, H, str(self.opts.get("vertical_bg")))

    def _reader(self) -> DirectFFmpegSegmentReader:
        e = self.entry
        return self.pool.get(id(self), lambda: DirectFFmpegSegmentReader(self.path, e.video_start, self.duration, self.fps,
                                                                       self.src, self.crop, self.out,
                                                                       rotate=e.rotate_deg,
                                                                       sharpness=str(self.opts.get("video_sharpness", "normale"))))

    def frame(self, t: float) -> np.ndarray:
        fr = self._reader().get_frame(t)
        if self.compose:
            bg = self.bg_static.copy() if self.bg_static is not None else make_background(fr, self.W, self.H, "blur")
            ow, oh = fr.shape[1], fr.shape[0]
            x0, y0 = (self.W - ow) // 2, (self.H - oh) // 2
            bg[y0:y0 + oh, x0:x0 + ow] = fr
            out = bg
        else:
            out = fr.copy()
        return self.overlay.apply(out, getattr(self.entry, "display_place", None) or self.entry.location_name, self.when)


# =============================================================================
#  Mappe vettoriali offline animate
# =============================================================================
_COUNTRIES_CACHE: Optional[List[Tuple[Tuple[float, float, float, float], List[List[np.ndarray]], str]]] = None


def load_country_polygons(offline: bool) -> List[Tuple[Tuple[float, float, float, float], List[List[np.ndarray]], str]]:
    global _COUNTRIES_CACHE
    if _COUNTRIES_CACHE is not None:
        return _COUNTRIES_CACHE
    _COUNTRIES_CACHE = []
    path = None
    for name in ("ne_50m_admin_0_countries.geojson", "ne_110m_admin_0_countries.geojson"):
        p = CACHE_ROOT / name
        if p.exists() or (not offline and download_file([b + name for b in NATURAL_EARTH_MIRRORS], p, min_bytes=100000, timeout=120)):
            path = p
            break
    if path is None:
        LOG.warning("Confini Natural Earth non disponibili: mappe senza sagome dei Paesi")
        return _COUNTRIES_CACHE
    try:
        gj = json.loads(path.read_text(encoding="utf-8"))
        for ft in gj.get("features", []):
            polys = geometry_polygons(ft.get("geometry") or {})
            if not polys:
                continue
            pts = np.concatenate([p[0] for p in polys])
            bbox = (pts[:, 0].min(), pts[:, 1].min(), pts[:, 0].max(), pts[:, 1].max())
            props = ft.get("properties") or {}
            _COUNTRIES_CACHE.append((bbox, polys, props.get("NAME_IT") or props.get("NAME") or ""))
    except Exception as e:
        LOG.warning("GeoJSON Paesi non leggibile: %s", e)
    return _COUNTRIES_CACHE


class MapSegment(Segment):
    kind = "map"

    def __init__(self, entry: TimelineEntry, W: int, H: int, geo: Optional[LocalItalianGeoDB], offline: bool):
        super().__init__(entry.duration or MAP_DUR, entry)
        self.W, self.H, self.geo, self.offline = W, H, geo, offline
        self.base: Optional[np.ndarray] = None
        self.min_dur, self.max_dur = max(2.5, self.duration * 0.8), self.duration * 1.25

    def _prepare(self) -> None:
        if self.base is not None:
            return
        e, W, H = self.entry, self.W, self.H
        a, b = e.map_from or e.map_to or {}, e.map_to or e.map_from or {}
        lat_a, lon_a = float(a.get("lat") or 0), float(a.get("lon") or 0)
        lat_b, lon_b = float(b.get("lat") or 0), float(b.get("lon") or 0)
        dist = haversine_km(lat_a, lon_a, lat_b, lon_b)
        # un solo luogo (partenza = arrivo): mappa "siamo qui" con un unico segnaposto, senza rotta
        self.single = dist < 1.0
        if self.single:
            lat_b, lon_b = lat_a, lon_a
        lat0 = (lat_a + lat_b) / 2.0
        kx = math.cos(math.radians(lat0))
        span_x = max(abs(lon_b - lon_a) * kx, 4.0 if self.single else 1.2)  # un solo luogo: un po' di regione attorno
        span_y = max(abs(lat_b - lat_a), 2.5 if self.single else 0.8)
        ar = W / H
        if span_x / span_y < ar:
            span_x = span_y * ar
        span_x *= 1.6
        span_y = span_x / ar
        cxm, cym = (lon_a + lon_b) / 2.0 * kx, lat0
        self.proj = lambda lat, lon: (((lon * kx) - (cxm - span_x / 2)) / span_x * W, ((cym + span_y / 2) - lat) / span_y * H)
        lon_min, lon_max = (cxm - span_x / 2) / kx, (cxm + span_x / 2) / kx
        lat_min, lat_max = cym - span_y / 2, cym + span_y / 2
        ss = 2
        k = px_scale(H)
        lw1 = round(k)
        im = Image.new("RGB", (W * ss, H * ss), (24, 42, 64))
        d = ImageDraw.Draw(im)
        for bbox, polys, _nm in load_country_polygons(self.offline):
            if bbox[2] < lon_min - 1 or bbox[0] > lon_max + 1 or bbox[3] < lat_min - 1 or bbox[1] > lat_max + 1:
                continue
            for rings in polys:
                pts = [(self.proj(la, lo)[0] * ss, self.proj(la, lo)[1] * ss) for lo, la in rings[0]]
                if len(pts) >= 3:
                    d.polygon(pts, fill=(58, 70, 58), outline=(120, 132, 110), width=lw1)
        # reticolo
        step = 1 if span_y < 8 else (5 if span_y < 40 else 10)
        for g in range(int(math.floor(lat_min)), int(math.ceil(lat_max)) + 1):
            if g % step == 0:
                y = self.proj(g, 0)[1] * ss
                d.line([(0, y), (W * ss, y)], fill=(40, 60, 84), width=lw1)
        for g in range(int(math.floor(lon_min)), int(math.ceil(lon_max)) + 1):
            if g % step == 0:
                x = self.proj(0, g)[0] * ss
                d.line([(x, 0), (x, H * ss)], fill=(40, 60, 84), width=lw1)
        im = im.resize((W, H), Image.LANCZOS).convert("RGBA")
        d = ImageDraw.Draw(im)
        small = get_font(max(12, H // 46))
        # citta' contestuali in italiano
        if self.geo is not None:
            for c in self.geo.cities_in_bbox(lat_min, lon_min, lat_max, lon_max, limit=9):
                if haversine_km(c["lat"], c["lon"], lat_a, lon_a) < span_y * 8 or haversine_km(c["lat"], c["lon"], lat_b, lon_b) < span_y * 8:
                    continue
                x, y = self.proj(c["lat"], c["lon"])
                d.ellipse([x - 3 * k, y - 3 * k, x + 3 * k, y + 3 * k], fill=(200, 200, 190, 255))
                d.text((x + 6 * k, y - small.size // 2 - 2 * k), c["name"], font=small, fill=(205, 205, 195, 255))
        big = get_font(max(16, H // 26), True)
        self.pa = self.proj(lat_a, lon_a)
        self.pb = self.proj(lat_b, lon_b)
        for p, name in (((self.pa, a.get("name", "")),) if self.single else ((self.pa, a.get("name", "")), (self.pb, b.get("name", "")))):
            d.ellipse([p[0] - 7 * k, p[1] - 7 * k, p[0] + 7 * k, p[1] + 7 * k], fill=(255, 255, 255, 255))
            tw, th = text_size(d, name, big)
            tx = min(max(8 * k, p[0] - tw / 2), W - tw - 8 * k)
            ty = p[1] - th - 22 * k if p[1] > H * 0.2 else p[1] + 16 * k
            d.text((tx + 2 * k, ty + 2 * k), name, font=big, fill=(0, 0, 0, 200))
            d.text((tx, ty), name, font=big, fill=(255, 255, 255, 255))
        if self.single:
            title = (e.location_name or a.get("name", "")).strip()
        else:
            title = f"{a.get('name', '')}  →  {b.get('name', '')}   •   {fmt_km_it(e.distance_km or dist)}"
        tf = fit_text(d, title, int(W * 0.9), max(18, H // 22), True)
        tw, th = text_size(d, title, tf)
        d.rectangle([0, H - th * 2.4, W, H], fill=(0, 0, 0, 120))
        d.text(((W - tw) / 2, H - th * 1.75), title, font=tf, fill=(255, 255, 255, 255))
        self.base = np.asarray(im.convert("RGB"), dtype=np.uint8).copy()
        # rotta Bezier quadratica con punto di controllo perpendicolare
        (x0, y0), (x1, y1) = self.pa, self.pb
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        dx, dy = x1 - x0, y1 - y0
        L = math.hypot(dx, dy) or 1.0
        px, py = -dy / L, dx / L  # perpendicolare, orientata verso l'alto
        if py > 0:
            px, py = -px, -py
        cx, cy = mx + px * L * 0.22, my + py * L * 0.22
        tt = np.linspace(0, 1, 200)
        self.curve = np.stack([(1 - tt) ** 2 * x0 + 2 * (1 - tt) * tt * cx + tt ** 2 * x1,
                               (1 - tt) ** 2 * y0 + 2 * (1 - tt) * tt * cy + tt ** 2 * y1], axis=1)

    def frame(self, t: float) -> np.ndarray:
        self._prepare()
        assert self.base is not None
        out = self.base.copy()
        lw = max(3, self.H // 200)
        edge = round(2 * px_scale(self.H))
        if self.single:
            # segnaposto che "pulsa" sul luogo
            cx, cy = int(self.pa[0] * 16), int(self.pa[1] * 16)
            k = 0.5 + 0.5 * math.sin(t * 4.0)
            cv2.circle(out, (cx, cy), int((lw * 6 + lw * 4 * k) * 16), (255, 200, 60), max(2, lw // 2), cv2.LINE_AA, shift=4)
            cv2.circle(out, (cx, cy), (lw * 3) * 16, (255, 90, 90), -1, cv2.LINE_AA, shift=4)
            cv2.circle(out, (cx, cy), (lw * 3) * 16, (255, 255, 255), edge, cv2.LINE_AA, shift=4)
            return out
        p = ease_sin((t - 0.3) / max(0.1, self.duration * 0.72))
        n = max(2, int(p * (len(self.curve) - 1)) + 1)
        pts = np.round(self.curve[:n] * 16).astype(np.int32)
        lw = max(3, self.H // 200)
        cv2.polylines(out, [pts.reshape(-1, 1, 2)], False, (0, 0, 0), lw + round(3 * px_scale(self.H)), cv2.LINE_AA, shift=4)
        cv2.polylines(out, [pts.reshape(-1, 1, 2)], False, (255, 200, 60), lw, cv2.LINE_AA, shift=4)
        hx, hy = self.curve[n - 1]
        cv2.circle(out, (int(hx * 16), int(hy * 16)), (lw * 3) * 16, (255, 90, 90), -1, cv2.LINE_AA, shift=4)
        cv2.circle(out, (int(hx * 16), int(hy * 16)), (lw * 3) * 16, (255, 255, 255), edge, cv2.LINE_AA, shift=4)
        return out

    def release(self) -> None:
        self.base = None


# =============================================================================
#  Compositore: un unico VideoClip con bisect_right e crossfade NumPy
# =============================================================================
class TimelineCompositor:
    def __init__(self, segments: List[Segment], W: int, H: int):
        self.segments = segments
        self.W, self.H = W, H
        self.layout()
        self._last_active: set = set()

    def layout(self) -> None:
        t = 0.0
        self.overlaps: List[float] = []
        for i, s in enumerate(self.segments):
            if i > 0:
                prev = self.segments[i - 1]
                ov = min(TRANSITION_DUR, 0.4 * prev.duration, 0.4 * s.duration)
                t -= ov
                self.overlaps.append(ov)
            s.start = t
            t += s.duration
        self.total = t
        self.starts = [s.start for s in self.segments]

    def make_frame(self, t: float) -> np.ndarray:
        if not self.segments:
            return np.zeros((self.H, self.W, 3), np.uint8)
        t = min(max(0.0, t), self.total - 1e-6)
        i = max(0, bisect.bisect_right(self.starts, t) - 1)
        cur = self.segments[i]
        active = {i}
        frame = cur.frame(min(cur.duration, t - cur.start))
        if i > 0:
            prev = self.segments[i - 1]
            if t < prev.start + prev.duration:  # al massimo 2 segmenti attivi
                active.add(i - 1)
                ov = self.overlaps[i - 1]
                a = ease_sin((t - cur.start) / max(1e-3, ov))
                pf = prev.frame(min(prev.duration, t - prev.start))
                frame = cv2.addWeighted(pf, 1.0 - a, frame, a, 0.0)
        for j in self._last_active - active:  # libera memoria dei segmenti conclusi
            if j < min(active):
                self.segments[j].release()
        self._last_active = active
        return frame


def beat_sync_segments(comp: TimelineCompositor, beats: np.ndarray, window: float = 0.35) -> int:
    """Allinea i punti medi delle transizioni ai beat piu' vicini, rispettando i limiti di durata."""
    if beats is None or len(beats) == 0:
        return 0
    moved = 0
    for i in range(1, len(comp.segments)):
        comp.layout()
        prev, cur = comp.segments[i - 1], comp.segments[i]
        ov = comp.overlaps[i - 1]
        mid = cur.start + ov / 2.0
        j = int(np.searchsorted(beats, mid))
        cands = [beats[k] for k in (j - 1, j) if 0 <= k < len(beats)]
        if not cands:
            continue
        b = min(cands, key=lambda x: abs(x - mid))
        delta = b - mid
        if abs(delta) > window or abs(delta) < 0.02:
            continue
        nd = prev.duration + delta
        if not prev.beat_flexible and delta > 0:
            continue
        if prev.min_dur - 1e-6 <= nd <= prev.max_dur + 1e-6:
            prev.duration = nd
            moved += 1
    comp.layout()
    return moved


def build_chapters(comp: TimelineCompositor) -> List[Tuple[float, str]]:
    chapters: List[Tuple[float, str]] = [(0.0, "Introduzione")]
    last = None
    for s in comp.segments:
        e = s.entry
        if e is None:
            continue
        key = e.city_name or ""
        if not key or key == last:
            continue
        title = f"{e.city_name}, {e.country}" if e.country and e.country != e.city_name else e.city_name
        chapters.append((max(0.0, s.start), title))
        last = key
    if comp.segments and comp.segments[-1].entry is None and len(comp.segments) > 1:
        chapters.append((comp.segments[-1].start, "Fine"))
    out: List[Tuple[float, str]] = []
    for t, name in chapters:  # niente capitoli piu' corti di 1s
        if out and t - out[-1][0] < 1.0:
            out[-1] = (out[-1][0], name) if out[-1][0] > 0 else out[-1]
            continue
        out.append((t, name))
    return out


def write_ffmetadata(path: Path, chapters: Sequence[Tuple[float, str]], total: float, title: str) -> None:
    def esc(s: str) -> str:
        return re.sub(r"([=;#\\\n])", r"\\\1", s)

    lines = [";FFMETADATA1", f"title={esc(title or APP_NAME)}", f"encoder={APP_NAME} {APP_VERSION}"]
    for k, (t, name) in enumerate(chapters):
        end = chapters[k + 1][0] if k + 1 < len(chapters) else total
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(t * 1000)}", f"END={int(max(t + 0.5, end) * 1000)}", f"title={esc(name)}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_chapters_txt(path: Path, chapters: Sequence[Tuple[float, str]]) -> None:
    path.write_text("\n".join(f"{fmt_hms(t)} {name}" for t, name in chapters) + "\n", encoding="utf-8")


# =============================================================================
#  Encoder (GPU reale con fallback libx264) e scrittura MP4
# =============================================================================
@dataclass(frozen=True)
class OutputFormat:
    width: int
    height: int
    youtube: bool = False


# "2k" = 1440p (QHD). "youtube" segue https://support.google.com/youtube/answer/1722171 ed esce in 4K anche con
# sorgenti Full HD, perche' YouTube assegna ai caricamenti 4K un bitrate molto piu' alto.
OUTPUT_FORMATS: Dict[str, OutputFormat] = {
    "1080p": OutputFormat(1920, 1080), "2k": OutputFormat(2560, 1440), "4k": OutputFormat(3840, 2160),
    "youtube": OutputFormat(3840, 2160, youtube=True),
}


def output_size(args: argparse.Namespace) -> Tuple[int, int, bool]:
    """(larghezza, altezza, profilo YouTube) del render finale: il formato, se scelto, vince su --resolution."""
    of = OUTPUT_FORMATS.get(getattr(args, "output_format", "") or "")
    if of is not None:
        return of.width, of.height, of.youtube
    m = re.match(r"(\d+)x(\d+)", str(args.resolution))
    return (int(m.group(1)), int(m.group(2)), False) if m else (1920, 1080, False)


_ENCODER_CACHE: Dict[bool, str] = {}


def detect_encoder(force_cpu: bool = False) -> str:
    if force_cpu:
        return "libx264"
    if False in _ENCODER_CACHE:
        return _ENCODER_CACHE[False]
    sysname = platform.system()
    if sysname == "Darwin":
        cands = ["h264_videotoolbox"]
    elif sysname == "Windows":
        cands = ["h264_nvenc", "h264_qsv", "h264_amf"]
    else:
        cands = ["h264_nvenc", "h264_qsv", "h264_amf"]
    chosen = "libx264"
    try:
        enc = run_ffmpeg(["-encoders"], timeout=20).stdout.decode("utf-8", errors="replace")
        for c in cands:
            if c not in enc:
                continue
            test = run_ffmpeg(["-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=256x256:r=30:d=0.5",
                               "-c:v", c, "-pix_fmt", "yuv420p", "-f", "null", "-"], timeout=30)
            if test.returncode == 0:
                chosen = c
                break
            LOG.debug("Encoder %s presente ma non funzionante", c)
    except Exception as e:
        LOG.debug("Rilevamento encoder fallito: %s", e)
    _ENCODER_CACHE[False] = chosen
    return chosen


def encoder_params(codec: str, preset: str, H: int, preview: bool, youtube: bool = False) -> List[str]:
    if codec == "libx264":
        crf = "26" if preview else ("17" if youtube else "18")
        return ["-preset", preset, "-crf", crf, "-profile:v", "high"]
    br = "60M" if youtube else ("45M" if H >= 2000 else "22M" if H >= 1400 else "12M" if H >= 1000 else "5M")
    if codec == "h264_nvenc":
        return ["-preset", "p7" if youtube else "p5", "-rc", "vbr", "-cq", "18" if youtube else "21", "-b:v", "0",
                "-maxrate", br, "-profile:v", "high"]
    if codec == "h264_videotoolbox":
        return ["-b:v", br, "-allow_sw", "1"]
    if codec == "h264_qsv":
        return ["-global_quality", "18" if youtube else "22", "-preset", "slow" if youtube else "medium"]
    if codec == "h264_amf":
        q = ("quality", "18", "20") if youtube else ("balanced", "21", "23")
        return ["-quality", q[0], "-rc", "cqp", "-qp_i", q[1], "-qp_p", q[2]]
    return []


def youtube_params(codec: str, fps: float) -> List[str]:
    """Struttura del file consigliata da YouTube: GOP chiuso di mezzo secondo, 2 B-frame, audio 48 kHz, niente edit list."""
    p = ["-g", str(max(1, int(round(fps / 2)))), "-ar", "48000", "-use_editlist", "0"]
    if codec != "h264_amf":  # molte GPU AMD non hanno i B-frame H.264
        p += ["-bf", "2"]
    if codec == "libx264":
        p += ["-flags", "+cgop"]
    return p


def encode_mp4(clip, out_path: Path, W: int, H: int, fps: float, total: float, audio_wav: Optional[Path],
               meta_path: Optional[Path], codec: str, preset: str, preview: bool,
               youtube: bool = False) -> None:
    """Invia i frame RGB del VideoClip a ffmpeg (yuv420p, +faststart, capitoli FFMETADATA1)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(out_path.stem + ".rendering" + out_path.suffix)
    n_frames = max(1, int(round(total * fps)))
    cmd = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{W}x{H}", "-r", f"{fps:g}", "-i", "-"]
    idx = 1
    if audio_wav is not None:
        cmd += ["-i", str(audio_wav)]
        audio_idx = idx
        idx += 1
    if meta_path is not None:
        cmd += ["-f", "ffmetadata", "-i", str(meta_path)]
        meta_idx = idx
        idx += 1
    cmd += ["-map", "0:v:0"]
    if audio_wav is not None:
        cmd += ["-map", f"{audio_idx}:a:0", "-c:a", "aac", "-b:a", "384k" if youtube else "192k"]
    if meta_path is not None:
        cmd += ["-map_metadata", str(meta_idx), "-map_chapters", str(meta_idx)]
    cmd += ["-c:v", codec] + encoder_params(codec, preset, H, preview, youtube)
    if youtube:
        cmd += youtube_params(codec, fps)
    # colori BT.709 dichiarati nel file: senza, ffmpeg converte in BT.601 e i lettori (e YouTube) mostrano tinte alterate
    cmd += ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
                   "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
    cmd += ["-movflags", "+faststart+negative_cts_offsets" if youtube else "+faststart", "-t", f"{total:.3f}", str(tmp_out)]
    LOG.info("Encoder: %s  %dx%d @ %g fps  durata %s (%d frame)", codec, W, H, fps, fmt_hms(total), n_frames)
    LOG.debug("cmd: %s", " ".join(cmd))
    err_file = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err_file, **_popen_kwargs())
    pl = ProgressLogger("Rendering", n_frames)
    try:
        for i in range(n_frames):
            fr = clip.get_frame(i / fps)
            if fr.shape[0] != H or fr.shape[1] != W:
                fr = cv2.resize(fr, (W, H))
            proc.stdin.write(np.ascontiguousarray(fr, dtype=np.uint8).tobytes())  # type: ignore[union-attr]
            pl.update(i + 1)
        proc.stdin.close()  # type: ignore[union-attr]
        rc = proc.wait()
    except BrokenPipeError:
        rc = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        tmp_out.unlink(missing_ok=True)
        raise
    if rc != 0:
        err_file.seek(0)
        msg = err_file.read().decode("utf-8", errors="replace")[-2000:]
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg ({codec}) ha restituito {rc}: {msg}")
    os.replace(tmp_out, out_path)


# =============================================================================
#  Orchestrazione: analisi e rendering
# =============================================================================
def analysis_params(args: argparse.Namespace, ai: AIAnalyzer) -> str:
    """Parametri che cambiano il risultato dell'analisi di un file (parte della chiave della cache)."""
    return (f"v5|st={not args.no_straighten}|hl={not args.no_highlights}|max={args.max_video_dur}|"
            f"yn={ai.faces.yunet is not None}|haar={ai.faces.haar_face is not None}|an={ai.animals.available}")


def analyze_media_cached(kind: str, p: Path, media_dir: Path, ai: AIAnalyzer, cache: ScanCache, params: str,
                         args: argparse.Namespace) -> TimelineEntry:
    """Analisi di una foto o di un video, dalla cache se il file non e' cambiato."""
    st = p.stat()
    cached = cache.get(p, params + f"|{kind}")
    if cached is not None:
        e = TimelineEntry.from_dict(cached)
        e.path, e.rel_path = str(p.resolve()), str(p.relative_to(media_dir))
        if "device" not in cached:  # cache di versioni precedenti: aggiunge solo dispositivo e precisione GPS
            try:
                meta = extract_photo_metadata(p) if kind == "photo" else probe_video_metadata(p)
                e.device, e.gps_accuracy_m = meta.get("device") or "", meta.get("gps_accuracy")
                cache.put(p, params + f"|{kind}", e.to_dict())
            except Exception as ex:
                LOG.debug("metadati dispositivo non leggibili %s: %s", p, ex)
        if kind == "photo" and e.timestamp_source == "gps":  # cache di versioni < 5.8.2: rivaluta l'orario
            try:
                ts, src = resolve_photo_timestamp(extract_photo_metadata(p), p)
                if src != e.timestamp_source or dt_to_iso(ts) != e.timestamp:
                    e.set_dt(ts)
                    e.timestamp_source, e.timestamp_orig = src, None
                    cache.put(p, params + "|photo", e.to_dict())
            except Exception as ex:
                LOG.debug("orario non rivalutabile %s: %s", p, ex)
        if kind == "photo" and not args.no_straighten and cached.get("tilt_algo") != TILT_ALGO_VERSION:
            try:  # cache di versioni < 5.9.4: ricalcola solo l'inclinazione, non tutta l'analisi
                e.auto_tilt_deg = e.straighten_deg = estimate_horizon_tilt_deg(load_image_rgb(p, max_side=1280))
                cache.put(p, params + "|photo", {**e.to_dict(), "tilt_algo": TILT_ALGO_VERSION})
            except Exception as ex:
                LOG.debug("inclinazione non ricalcolabile %s: %s", p, ex)
    elif kind == "photo":
        e = analyze_photo(p, media_dir, ai, not args.no_straighten)
        cache.put(p, params + "|photo", {**e.to_dict(), "tilt_algo": TILT_ALGO_VERSION})
    else:
        e = analyze_video(p, media_dir, ai, args.max_video_dur, not args.no_highlights)
        cache.put(p, params + "|video", e.to_dict())
    e.file_size, e.file_mtime = st.st_size, st.st_mtime
    return e


def run_analysis(args: argparse.Namespace) -> Tuple[List[TimelineEntry], List[Dict[str, Any]], Optional[LocalItalianGeoDB]]:
    media_dir = Path(args.media_dir).expanduser().resolve()
    if not media_dir.is_dir():
        raise SystemExit(f"Cartella media non trovata: {media_dir}")
    photos, videos = scan_media_dir(media_dir, recursive=not getattr(args, "no_recursive", False),
                                    include_raw=getattr(args, "include_raw", False))
    LOG.info("Trovati %d foto e %d video in %s", len(photos), len(videos), media_dir)
    if not photos and not videos:
        raise SystemExit("Nessun media trovato.")
    ai = AIAnalyzer(offline=args.offline)
    LOG.info("AI: volti=%s (%s), animali=%s, OpenCV %s", ai.faces.available,
             "YuNet" if ai.faces.yunet is not None else ("Haar" if ai.faces.haar_face is not None else "-"),
             ai.animals.available, cv2.__version__)
    cache = ScanCache()
    params = analysis_params(args, ai)
    from concurrent.futures import ThreadPoolExecutor
    jobs = [("photo", p) for p in photos] + [("video", v) for v in videos]
    pl = ProgressLogger("Analisi media", len(jobs))
    entries: List[TimelineEntry] = []
    done = [0]
    lock = threading.Lock()

    def work(job: Tuple[str, Path]) -> TimelineEntry:
        e = analyze_media_cached(job[0], job[1], media_dir, ai, cache, params, args)
        with lock:
            done[0] += 1
            pl.update(done[0])
        return e

    workers = max(1, min(4, (os.cpu_count() or 2)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        entries = list(ex.map(work, jobs))
    cache.close()
    # progetto da cui riprendere le impostazioni: con --new-timeline e' quello originale, che resta com'e'
    fresh_timeline = bool(getattr(args, "new_timeline", None))
    src = args.new_timeline if fresh_timeline else args.export_manifest
    prev = Path(src) if src else None
    offsets, manual, ranges = load_time_corrections(prev)
    for spec in getattr(args, "time_offset", None) or []:
        dev, sep, val = str(spec).rpartition("=")
        if not sep or not dev.strip():
            raise SystemExit(f"--time-offset non valido: {spec!r} (formato DISPOSITIVO=OFFSET, es. \"Canon EOS=+1h\")")
        offsets[dev.strip()] = parse_time_offset(val)
    offsets = {k: parse_time_offset(v) for k, v in offsets.items() if parse_time_offset(v)}
    args.time_offsets, args.time_ranges = offsets, ranges
    for e in entries:
        if e.path in manual:
            e.timestamp_manual = manual[e.path]
    nfix = apply_time_corrections(entries, offsets, ranges)
    if nfix:
        LOG.info("Correzioni d'orario dell'utente applicate a %d elementi (%d dispositivi con offset, %d periodi, %d orari manuali)",
                 nfix, len(offsets), len(ranges), sum(1 for e in entries if e.timestamp_manual))
    devices = sorted({e.device for e in entries if e.device})
    if len(devices) > 1:
        LOG.info("Sorgenti diverse rilevate (%d dispositivi: %s): abbinamento per nome '%s'", len(devices),
                 ", ".join(devices[:6]) + ("…" if len(devices) > 6 else ""), args.name_match)
    validate_and_fix_spatiotemporal_coherency(entries, fix=not args.no_fix_anomalies, name_match=args.name_match)
    settle_aligned_times(entries, offsets, ranges)
    geo = LocalItalianGeoDB(offline=args.offline)
    geolocate_entries(entries, geo, infer_same_min=args.infer_location_min, infer_other_min=args.infer_location_other_min)
    entries.sort(key=lambda e: (e.dt or _dt.datetime.max, e.path))
    for e in entries:
        if not e.include and not e.ai_note:
            e.ai_note = "Esclusa"
    if not args.keep_duplicates:
        deduplicate_entries(entries, name_match=args.name_match)
    music_files = list_music_files(args.music_dir)
    tracks = load_music_tracks(music_files, trim=not args.no_trim_silence) if music_files else []
    if prev and prev.exists():
        n = merge_user_edits(entries, prev, skip=TIMELINE_EDITS if fresh_timeline else ())
        if n:
            LOG.info("Conservate le modifiche utente su %d elementi dal manifest precedente", n)
    flt = load_media_filter(prev, args)
    args.media_filter = flt
    filtered = apply_media_filter(entries, flt)
    if filtered:
        LOG.info("Filtro media: %d elementi fuori filtro (non usati per mappe e selezione sulla musica)", len(filtered))
    if not args.no_map:
        entries = insert_map_entries(entries, args.map_min_items, args.map_min_km)
        if prev and prev.exists() and not fresh_timeline:
            merge_user_edits([e for e in entries if e.kind == "map"], prev)
    if prev and prev.exists() and not fresh_timeline:
        n = restore_manual_maps(entries, prev)
        if n:
            LOG.info("Conservate %d mappe inserite a mano", n)
    mtot = music_total_duration(tracks)
    info = apply_duration_budget(entries, mtot, args.min_photo_dur, args.max_photo_dur)
    LOG.info("Budget: musica %s, %d foto -> %.2fs ciascuna (%d escluse per budget)", fmt_hms(mtot),
             info.get("photos_after", info["photos_before"]), info["per_photo"], info["dropped"])
    restore_media_filter(filtered)  # nel manifest restano "include": e' il filtro a escluderli, cosi' si puo' cambiarlo dopo
    for e in filtered:
        if e.kind == "photo" and e.duration <= 0 and "duration" not in e.user_edits:
            e.duration = round(info["per_photo"] or (args.min_photo_dur + args.max_photo_dur) / 2.0, 2)
    for e in entries:
        if e.include and not e.ai_note:
            parts = []
            if e.smile_score >= 0.5:
                parts.append(f"😊 sorriso {e.smile_score:.2f}")
            if e.animal_prob >= 0.4:
                parts.append(f"🐾 animale {e.animal_prob:.2f}")
            if abs(e.auto_tilt_deg) > 0:
                parts.append(f"raddrizzata {e.auto_tilt_deg:+.1f}°")
            e.ai_note = "Selezionata dall'AI" + (": " + ", ".join(parts) if parts else f" (qualità {e.quality_score:.2f})")
    music_meta = [{k: v for k, v in t.items() if k != "samples"} for t in tracks]
    return entries, music_meta, geo


# =============================================================================
#  Aggiornamento della lista media senza rianalizzare tutto
# =============================================================================
# affidabilita' dell'orario: twin/reanchored sono correzioni gia' decise dall'analisi completa
_TS_RANK = {"twin": 4, "reanchored": 4, "exif": 3, "gps": 3, "quicktime_creationdate": 3, "creation_time": 2, "file_mtime": 1}
_CONTENT_FIELDS = ("width", "height", "is_vertical", "dhash", "quality_score", "sharpness", "exposure", "face_count", "smile_score",
                   "animal_prob", "face_center", "face_box", "auto_tilt_deg", "video_duration", "has_audio", "file_size", "file_mtime")
_UNREADABLE_NOTES = ("Errore lettura", "Video non decodificabile")


def _quick_look(kind: str, p: Path) -> TimelineEntry:
    """Lettura veloce (metadati e un solo fotogramma, niente AI): quanto basta per capire se il contenuto e' lo stesso."""
    if kind == "photo":
        meta = extract_photo_metadata(p)
        ts, src = resolve_photo_timestamp(meta, p)
        e = TimelineEntry(kind="photo", path=str(p), width=meta["width"], height=meta["height"], timestamp_source=src)
        e.set_dt(ts)
        try:
            img = load_image_rgb(p, max_side=1280)
            e.height, e.width = img.shape[:2] if not e.width else (e.height, e.width)
            e.dhash = dhash_hex(img)
        except Exception as ex:
            LOG.debug("foto non leggibile %s: %s", p, ex)
        return e
    meta = probe_video_metadata(p)
    e = TimelineEntry(kind="video", path=str(p), video_duration=round(meta["duration"], 3), timestamp_source=meta["source"])
    e.set_dt(meta["local_dt"])
    frame = probe_video_upright_frame(p, min(1.0, meta["duration"] / 2.0))
    if frame is not None:
        e.height, e.width = frame.shape[:2]
        e.dhash = dhash_hex(frame)
    return e


def _shot_time_differs(a: TimelineEntry, b: TimelineEntry) -> bool:
    """True se entrambi gli orari vengono dallo stesso tipo di metadato affidabile e sono diversi."""
    ta, tb = iso_to_dt(a.timestamp_orig or a.timestamp), iso_to_dt(b.timestamp_orig or b.timestamp)
    return a.timestamp_source == b.timestamp_source and a.timestamp_source in RELIABLE_TS_SOURCES and ta is not None \
        and tb is not None and abs((ta - tb).total_seconds()) > 1


def _same_content(a: TimelineEntry, b: TimelineEntry) -> bool:
    """Stesse dimensioni, stesso orientamento, stessa immagine e stessa durata."""
    return (a.width, a.height) == (b.width, b.height) and hamming_hex(a.dhash, b.dhash) <= 2 \
        and abs(a.video_duration - b.video_duration) <= 0.1 and not _shot_time_differs(a, b)


def _same_shot(a: TimelineEntry, b: TimelineEntry) -> bool:
    """Lo stesso scatto anche se modificato (ruotato, ricompresso...)."""
    if a.kind != b.kind:
        return False
    if a.kind == "video":
        return a.video_duration > 0 and abs(a.video_duration - b.video_duration) <= 0.5
    if a.timestamp_source in RELIABLE_TS_SOURCES and a.timestamp_source == b.timestamp_source:
        return not _shot_time_differs(a, b)
    return hamming_hex(a.dhash, b.dhash) <= 10


def _names_related(a: Any, b: Any) -> bool:
    """IMG_1234.MOV / IMG_1234_ruotato.mp4 / ruotato-IMG_1234.mp4: un nome contiene l'altro come parola intera."""
    x, y = sorted((Path(a).stem.lower(), Path(b).stem.lower()), key=len)
    return len(x) >= 3 and bool(re.search(rf"(?<![^\W_]){re.escape(x)}(?![^\W_])", y)) or file_prefix(a) == file_prefix(b)


def _keep_known_metadata(e: TimelineEntry, old: TimelineEntry) -> bool:
    """ffmpeg e altri programmi perdono spesso data, GPS e fotocamera: dove il file nuovo non li ha si tengono
    quelli gia' noti. Ritorna True se ha recuperato qualcosa."""
    kept = False
    rn, ro = _TS_RANK.get(e.timestamp_source, 0), _TS_RANK.get(old.timestamp_source, 0)
    # creation_time e' in UTC: senza il GPS del file originale il fuso orario sarebbe sbagliato
    tz_lost = rn == ro == 2 and old.has_gps and not e.has_gps
    if rn < ro or rn <= 1 or tz_lost:
        e.timestamp, e.timestamp_source = old.timestamp_orig or old.timestamp, old.timestamp_source
        kept = True
    if not e.has_gps and old.has_gps:
        e.lat, e.lon, e.gps_accuracy_m, e.location_source = old.lat, old.lon, old.gps_accuracy_m, old.location_source
        kept = True
    if not e.device and old.device:
        e.device = old.device
        kept = True
    return kept


def _apply_new_content(e: TimelineEntry, fresh: TimelineEntry) -> Tuple[bool, bool]:
    """Porta in e (con le modifiche dell'utente) i dati riletti dal file. fresh ha gia' i metadati recuperati da
    _keep_known_metadata. Ritorna (luogo da ricalcolare, regolazioni di geometria azzerate)."""
    turned = hamming_hex(e.dhash, fresh.dhash) > 10 or (e.width > e.height) != (fresh.width > fresh.height)
    new_length = abs(e.video_duration - fresh.video_duration) > 0.5
    moved = fresh.has_gps and (not e.has_gps or haversine_km(e.lat, e.lon, fresh.lat, fresh.lon) > 0.05)
    was_unreadable = e.ai_note.startswith(_UNREADABLE_NOTES)
    for f in _CONTENT_FIELDS:
        setattr(e, f, getattr(fresh, f))
    e.device = fresh.device
    if fresh.timestamp != (e.timestamp_orig or e.timestamp):
        e.timestamp = e.timestamp_orig = fresh.timestamp
    e.timestamp_source = fresh.timestamp_source
    if moved:
        e.lat, e.lon, e.gps_accuracy_m, e.location_source = fresh.lat, fresh.lon, fresh.gps_accuracy_m, "gps"
    reset = False
    if turned:  # le regolazioni fatte sull'immagine di prima non valgono piu': un file gia' ruotato girerebbe due volte
        reset = bool(e.rotate_deg or e.crop_rect or ("straighten_deg" in e.user_edits and e.straighten_deg))
        e.rotate_deg, e.crop_rect = 0, None
        e.user_edits = [f for f in e.user_edits if f not in ("rotate_deg", "crop_rect", "straighten_deg")]
    if "straighten_deg" not in e.user_edits:
        e.straighten_deg = fresh.straighten_deg
    if e.kind == "video" and (new_length or was_unreadable):
        e.video_start, e.video_end = fresh.video_start, fresh.video_end
        if "duration" in e.user_edits:
            e.duration = round(min(e.duration, max(0.5, fresh.video_duration - fresh.video_start)), 2)
        else:
            e.duration = fresh.duration
    if not fresh.include:
        e.include, e.ai_note = False, fresh.ai_note
    elif was_unreadable:
        e.ai_note = fresh.ai_note
        e.include = True
    return moved, reset


def _insert_by_time(entries: List[TimelineEntry], e: TimelineEntry) -> None:
    """Mette e nel punto giusto della timeline senza spostare gli altri; le mappe restano attaccate all'elemento che segue."""
    pos = len(entries)
    if e.dt is not None:
        pos = next((i for i, x in enumerate(entries) if x.kind != "map" and x.dt is not None and x.dt > e.dt), pos)
        while 0 < pos < len(entries) and entries[pos - 1].kind == "map":
            pos -= 1
    entries.insert(pos, e)


def _update_analysis(e: TimelineEntry, new: TimelineEntry) -> None:
    """Porta in e i dati della nuova analisi senza toccare scelte di montaggio, orario e modifiche dell'utente."""
    if new.ai_note.startswith(_UNREADABLE_NOTES):
        return
    for f in _CONTENT_FIELDS:
        setattr(e, f, getattr(new, f))
    if "straighten_deg" not in e.user_edits and not e.crop_rect:  # il ritaglio e' stato disegnato sulla foto gia' raddrizzata
        e.straighten_deg = new.straighten_deg
    e.device = e.device or new.device
    if not e.has_gps and new.has_gps:
        e.lat, e.lon, e.gps_accuracy_m, e.location_source = new.lat, new.lon, new.gps_accuracy_m, "gps"


def _relocate(entries: Sequence[TimelineEntry], geo: LocalItalianGeoDB, args: argparse.Namespace, custom_names: Iterable[str]) -> int:
    """Ricalcola i nomi dei luoghi di tutti i media e li riporta nelle mappe, che restano dove sono.

    Le etichette scritte a mano non cambiano. Dove OpenStreetMap non risponde (offline, rete assente) si tiene il
    nome gia' presente: quello ricavato dai soli dati locali e' meno preciso. Ritorna quanti media hanno cambiato luogo."""
    media = [e for e in entries if e.kind != "map"]
    before = {id(e): (e.location_name, e.city_name) for e in media}
    notes = {id(e): e.note for e in media}
    targets = []
    pl = ProgressLogger("Geolocalizzazione", len(media))
    for i, e in enumerate(media, 1):
        if not e.location_name or not e.has_gps or geo.osm_reverse(e.lat, e.lon):
            targets.append(e)
        pl.update(i)
    for e in targets:  # la nota "luogo dedotto da" verra' riscritta
        e.note = " | ".join(t for t in e.note.split(" | ") if not t.startswith("≈ Luogo dedotto da "))
    geolocate_entries(list(media), geo, infer_same_min=args.infer_location_min, infer_other_min=args.infer_location_other_min,
                      targets=targets)
    for e in targets:
        if "≈ Luogo dedotto da " in notes[id(e)] and "≈ Luogo dedotto da " not in e.note:
            e.note = notes[id(e)]
    current = {e.city_name for e in media}
    moves: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in media:
        old_city = before[id(e)][1]
        if old_city and e.city_name and old_city != e.city_name:
            moves[old_city][e.city_name] += 1
    keep = current | set(custom_names)
    renamed = {old: max(new, key=lambda k: new[k]) for old, new in moves.items() if old not in keep}
    for m in entries:
        if m.kind != "map":
            continue
        a, b = m.map_from or {}, m.map_to or {}
        auto_label = m.location_name == f"{a.get('name')} → {b.get('name')}"
        single = m.location_name == a.get("name") == b.get("name")
        for end in (a, b):
            end_name = end.get("name")
            if end_name in renamed:
                end["name"] = renamed[end_name]
        m.city_name = renamed.get(m.city_name, m.city_name)
        if "location_name" not in m.user_edits and (auto_label or single):
            m.location_name = a["name"] if single else f"{a['name']} → {b['name']}"
    return sum(1 for e in media if (e.location_name, e.city_name) != before[id(e)])


def versioned_path(path: Path, n: Optional[int] = None) -> Path:
    """viaggio.json -> viaggio_V2.json, viaggio_V2.json -> viaggio_V3.json: sempre dopo l'ultima versione presente
    nella cartella. Con n usa quel numero."""
    path = Path(path)
    m = re.match(r"^(.*?)(?:_v(\d+))?$", path.stem, re.IGNORECASE)
    stem, used = m.group(1) or path.stem, int(m.group(2) or 1)
    if n is None:
        rx = re.compile(re.escape(stem) + r"_v(\d+)" + re.escape(path.suffix), re.IGNORECASE)
        found = [rx.fullmatch(p.name) for p in path.parent.iterdir()] if path.parent.is_dir() else []
        n = max([used] + [int(f.group(1)) for f in found if f]) + 1
    return path.with_name(f"{stem}_V{n}{path.suffix}")


def prepare_new_timeline(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """--new-timeline: prende cartelle, titoli e opzioni dal progetto e scrive la proposta in un nuovo file _Vn."""
    src = Path(args.new_timeline).expanduser().resolve()
    data = read_manifest_json(src)
    apply_options_to_args(args, data.get("options") or {}, parser)
    args.media_dir = args.media_dir or data.get("media_dir") or None
    if not args.media_dir:
        raise SystemExit("Il progetto non ha una cartella media")
    args.music_dir = args.music_dir or data.get("music_dir") or None
    args.title = args.title or data.get("title") or ""
    if args.subtitle is None:
        args.subtitle = data.get("subtitle") or None
    dst = Path(args.export_manifest).expanduser().resolve() if args.export_manifest else versioned_path(src)
    if dst.exists():
        raise SystemExit(f"Esiste gia': {dst}")
    if not args.output_explicit:
        out = Path(data.get("output") or src.with_suffix(".mp4"))
        num = re.search(r"_v(\d+)$", dst.stem, re.IGNORECASE)
        args.output = str(versioned_path(out, int(num.group(1)) if num else None))
    args.new_timeline, args.export_manifest, args.dry_run = str(src), str(dst), True


def refresh_manifest(path: Path, args: argparse.Namespace, parser: argparse.ArgumentParser, reanalyze: bool = False) -> Dict[str, int]:
    """Allinea la lista del manifest ai file sul disco senza rianalizzare quelli rimasti uguali.

    - rinominati o spostati: riconosciuti da dimensione+data (o dal contenuto), tengono analisi e modifiche dell'utente;
    - modificati (per esempio ruotati con ffmpeg): si rilegge solo quel file, tenendo selezione, note, luogo e orario;
    - nuovi: analizzati e inseriti al loro posto; eliminati: tolti dalla lista.
    Selezione, durate, ordine e mappe degli altri elementi non cambiano.
    Con reanalyze (Ri-analizza) si rileggono anche i file rimasti uguali: si aggiornano dati dell'analisi e nomi dei
    luoghi, mentre la timeline e le modifiche dell'utente restano le stesse."""
    from concurrent.futures import ThreadPoolExecutor
    data = read_manifest_json(path)
    apply_options_to_args(args, data.get("options") or {}, parser)
    media_dir = Path(args.media_dir or data.get("media_dir") or "").expanduser().resolve()
    if not (args.media_dir or data.get("media_dir")) or not media_dir.is_dir():
        raise SystemExit(f"Cartella media non trovata: {media_dir}")
    photos, videos = scan_media_dir(media_dir, recursive=not args.no_recursive, include_raw=args.include_raw)
    LOG.info("Trovati %d foto e %d video in %s", len(photos), len(videos), media_dir)
    if not photos and not videos:
        raise SystemExit("Nessun media trovato: la lista non e' stata toccata.")
    kinds: Dict[Path, str] = {**{p: "photo" for p in photos}, **{p: "video" for p in videos}}
    stats = {p: p.stat() for p in kinds}
    by_path = {str(p.resolve()): p for p in kinds}
    by_path.update({str(p): p for p in kinds})
    entries = [TimelineEntry.from_dict(d) for d in data.get("entries") or [] if isinstance(d, dict)]
    media = [e for e in entries if e.kind != "map"]
    cache = ScanCache()

    def signature(e: TimelineEntry) -> Optional[Tuple[float, int]]:
        if e.file_size:
            return e.file_mtime, e.file_size
        row = cache.latest(e.path)  # progetti creati prima della 5.14: la firma sta nella cache dell'analisi
        return (row[0], row[1]) if row and _same_content(e, TimelineEntry.from_dict(row[2])) else None

    def matches(sig: Optional[Tuple[float, int]], p: Path) -> bool:
        return sig is not None and sig[1] == stats[p].st_size and abs(sig[0] - stats[p].st_mtime) < 1e-3

    # --- 1. file rimasti al loro posto: uguali, modificati, o sostituiti da un altro scatto ---------------
    sigs = {id(e): signature(e) for e in media}
    at_home = [(e, by_path[e.path]) for e in media if e.path in by_path]
    suspects = [(e, p) for e, p in at_home if not matches(sigs[id(e)], p)]
    workers = max(1, min(4, (os.cpu_count() or 2)))
    pl = ProgressLogger("Controllo file", len(suspects))
    looks: List[TimelineEntry] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, look in enumerate(ex.map(lambda ep: _quick_look(ep[0].kind, ep[1]), suspects), 1):
            looks.append(look)
            pl.update(i)
    claimed = {p for e, p in at_home if matches(sigs[id(e)], p)}
    changed: List[Tuple[TimelineEntry, Path]] = []
    replaced: List[Tuple[TimelineEntry, Path]] = []
    resigned = 0  # firme mancanti o vecchie da riscrivere anche se il contenuto e' lo stesso
    for (e, p), look in zip(suspects, looks):
        if _same_content(e, look):
            resigned += 1
        elif _same_shot(e, look):
            changed.append((e, p))
        else:
            replaced.append((e, p))
            continue
        claimed.add(p)
    # --- 2. stessa dimensione e stessa data sotto un altro nome ----------------------------------------------
    renamed: List[Tuple[TimelineEntry, Path]] = []
    lost = [e for e in media if e.path not in by_path] + [e for e, _ in replaced]
    free = [p for p in kinds if p not in claimed]
    options = {id(e): [p for p in free if kinds[p] == e.kind and matches(sigs[id(e)], p)] for e in lost}
    for e in list(lost):
        cands = [p for p in options[id(e)] if p in free]
        if len(cands) > 1:  # copie identiche: vince chi ha lo stesso nome in un'altra cartella
            cands = [p for p in cands if p.name == Path(e.path).name]
        rivals = [o for o in lost if o is not e and cands and cands[0] in options[id(o)]]
        if len(cands) == 1 and (not rivals or cands[0].name == Path(e.path).name):
            renamed.append((e, cands[0]))
            lost.remove(e)
            free.remove(cands[0])
    for e, p in replaced:
        if e in lost and p in free:
            changed.append((e, p))
            lost.remove(e)
            free.remove(p)
    # --- 3. analisi dei soli file modificati o sconosciuti -----------------------------------------------------
    jobs = [(kinds[p], p) for _, p in changed] + [(kinds[p], p) for p in free]
    fresh: Dict[Path, TimelineEntry] = {}
    params = ""
    if reanalyze:
        queued = {p for _, p in jobs}
        jobs += [(kinds[p], p) for p in kinds if p not in queued]
    if jobs:
        LOG.info("Da analizzare: %d file su %d", len(jobs), len(kinds))
        ai = AIAnalyzer(offline=args.offline)
        params = analysis_params(args, ai)
        pl = ProgressLogger("Analisi media", len(jobs))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, e in enumerate(ex.map(lambda j: analyze_media_cached(j[0], j[1], media_dir, ai, cache, params, args), jobs), 1):
                fresh[jobs[i - 1][1]] = e
                pl.update(i)
    # rinominati riconosciuti dal contenuto, o rinominati e modificati insieme (VID_1.MOV -> VID_1_ruotato.mp4)
    def same_name_and_shot(a: TimelineEntry, b: TimelineEntry) -> bool:
        # una foto che ha perso l'EXIF non ha piu' un orario da confrontare: basta il nome, dato che l'originale non c'e' piu'
        return _names_related(a.path, b.path) and (_same_shot(a, b) or (a.kind == "photo" and b.timestamp_source == "file_mtime"))

    for test in (_same_content, same_name_and_shot):
        pairs = [(e, p) for e in lost for p in free if e.kind == kinds[p] and test(e, fresh[p])]
        for e, p in pairs:
            if sum(1 for x in pairs if x[0] is e) == 1 and sum(1 for x in pairs if x[1] == p) == 1:
                (renamed if test is _same_content else changed).append((e, p))
                lost.remove(e)
                free.remove(p)
    if len(lost) > 5 and len(lost) > len(media) / 2:
        cache.close()
        raise SystemExit(f"Mancano {len(lost)} file su {len(media)}: la lista non e' stata toccata. Controlla che il disco o la "
                         "condivisione di rete sia montata e che la cartella media sia giusta. Se li hai davvero eliminati crea una Nuova timeline.")
    # --- 4. aggiornamento degli elementi ------------------------------------------------------------------------
    result = {"renamed": 0, "changed": len(changed), "added": len(free), "removed": len(lost), "reset": 0}
    offsets, ranges = data.get("time_offsets") or {}, data.get("time_ranges")
    new_names: Dict[str, str] = {}
    locate: List[TimelineEntry] = []
    reposition: List[TimelineEntry] = []

    def set_name(e: TimelineEntry, p: Path) -> None:
        old = e.rel_path or e.path
        for k, v in {**_name_fields(p), "rel_path": str(p.relative_to(media_dir))}.items():
            setattr(e, k, v)
        if e.rel_path != old:
            result["renamed"] += 1
            new_names[Path(old).name] = p.name
            LOG.info("Rinominato: %s -> %s", old, e.rel_path)

    def remember(p: Path, e: TimelineEntry) -> None:
        """I metadati recuperati valgono anche per una futura analisi completa."""
        d = {**e.to_dict(), "timestamp_orig": None, "timestamp_manual": None}
        if e.location_source == "gemello":
            d.update(lat=None, lon=None, gps_accuracy_m=None)
        if e.timestamp_source in ALIGNED_TS_SOURCES:  # l'allineamento lo rifara' l'analisi completa
            d["timestamp_source"] = "creation_time" if e.kind == "video" else "exif"
        d["location_source"] = ""
        cache.put(p, f"{params}|{e.kind}", {**d, "tilt_algo": TILT_ALGO_VERSION} if e.kind == "photo" else d)

    for e, p in renamed:
        cache.copy_path(e.path, p)
        set_name(e, p)
    for e, p in changed:
        before = e.timestamp
        if _keep_known_metadata(fresh[p], e):
            remember(p, fresh[p])
        moved, reset = _apply_new_content(e, fresh[p])
        set_name(e, p)
        apply_time_corrections([e], offsets, ranges)
        result["reset"] += reset
        if moved:
            locate.append(e)
        if e.timestamp != before:
            reposition.append(e)
        LOG.info("Modificato: %s (%dx%d)%s", e.rel_path, e.width, e.height,
                 ", rotazione e ritaglio fatti nel programma azzerati" if reset else "")
    for e in media:
        if e not in lost and e.path in by_path:
            st = stats[by_path[e.path]]
            e.file_size, e.file_mtime = st.st_size, st.st_mtime
    if reanalyze:
        done = {id(e) for e, _ in changed}
        for e in media:
            if e not in lost and id(e) not in done and e.path in by_path:
                _update_analysis(e, fresh[by_path[e.path]])
    if new_names:  # "Esclusa: stessa scena del video X": X ora si chiama in un altro modo
        rx = re.compile(r"(?<![\w.\-])(" + "|".join(re.escape(n) for n in sorted(new_names, key=len, reverse=True)) + r")(?![\w\-])")
        for e in entries:
            e.ai_note = rx.sub(lambda m: new_names[m.group(1)], e.ai_note)
            e.note = rx.sub(lambda m: new_names[m.group(1)], e.note)
    gone = {id(e) for e in lost} | {id(e) for e in reposition}
    for e in lost:
        LOG.info("Tolto dalla lista (file non trovato): %s", e.rel_path)
    entries = [e for e in entries if id(e) not in gone]
    known = [e for e in entries if e.kind != "map"]
    added = [fresh[p] for p in free]
    for e in added:
        orig = next((o for o in known if o.kind == e.kind and _names_related(o.path, e.path) and _same_shot(o, e)), None)
        if orig is not None:
            if _keep_known_metadata(e, orig):
                remember(Path(e.path), e)
            if e.include and e.kind == "video":
                e.include = False
                e.ai_note = f"Esclusa: sembra una copia di {Path(orig.path).name}"
        LOG.info("Aggiunto: %s", e.rel_path)
    apply_time_corrections(added, offsets, ranges)
    locate += added
    if reanalyze:
        places = [str(p.get("name") or "") for p in data.get("custom_places") or [] if isinstance(p, dict)]
        result["places"] = _relocate(entries + reposition + added, LocalItalianGeoDB(offline=args.offline), args, places)
    elif locate:
        geo = LocalItalianGeoDB(offline=args.offline) if any(e.has_gps for e in locate) else None
        geolocate_entries(known + reposition + added, geo, infer_same_min=args.infer_location_min,
                          infer_other_min=args.infer_location_other_min, targets=locate)
    if added and not args.keep_duplicates:
        # doppioni come nell'analisi, ma su copie: sugli elementi gia' in lista contano solo se la causa e' un file nuovo
        everyone = known + reposition + added
        copies = [dataclasses.replace(e) for e in everyone]
        deduplicate_entries(copies, name_match=args.name_match)
        names = {Path(e.path).name for e in added}
        for e, c in zip(everyone, copies):
            is_new = any(e is a for a in added)
            if e.include and not c.include and (is_new or ("include" not in e.user_edits and any(n in c.ai_note for n in names))):
                e.include, e.ai_note = False, c.ai_note
                if not is_new:
                    LOG.info("%s: %s", e.rel_path, e.ai_note)
    durations = [e.duration for e in known if e.kind == "photo" and e.include and e.duration > 0]
    for e in added:
        if e.kind == "photo":
            e.duration = round(float(np.median(durations)) if durations else (args.min_photo_dur + args.max_photo_dur) / 2.0, 2)
        if e.include and not e.ai_note:
            e.ai_note = "Aggiunta con Aggiorna lista"
    for e in sorted(reposition + added, key=lambda e: (e.dt or _dt.datetime.max, e.path)):
        _insert_by_time(entries, e)
    cache.close()
    touched = any(result.values())
    unsigned = any(isinstance(d, dict) and d.get("kind") != "map" and not d.get("file_size") for d in data.get("entries") or [])
    new_entries = [e.to_dict() for e in entries]
    touched = touched or (reanalyze and new_entries != data.get("entries"))
    if touched or resigned or unsigned:
        data["entries"] = new_entries
        data["stats"] = trip_stats(entries, args.map_min_items)
        write_manifest_json(path, data, backup=touched)
    LOG.info("Lista aggiornata: %d rinominati, %d modificati, %d nuovi, %d tolti, %d invariati", result["renamed"], result["changed"],
             result["added"], result["removed"], len(media) - len({id(e) for e, _ in renamed + changed}) - len(lost))
    print(f"[REFRESH] {json.dumps(result)}", flush=True)
    return result


PLACE_DETAIL_LEVELS = ("localita", "quartiere", "citta", "paese")


def place_label(e: TimelineEntry, detail: str = "localita") -> str:
    """Etichetta del luogo nel video secondo il livello di dettaglio scelto:
    localita = "Luogo • Quartiere, Citta', Paese" (com'e' nel manifest), quartiere = "Quartiere, Citta', Paese",
    citta = "Citta', Paese", paese = "Paese". Le etichette scritte a mano, le mappe e la navigazione restano invariate."""
    loc = e.location_name or ""
    if detail not in PLACE_DETAIL_LEVELS or detail == "localita" or e.kind == "map" or "location_name" in (e.user_edits or []):
        return loc
    if loc.startswith("In navigazione") or not e.city_name:
        return loc
    city, country = e.city_name, e.country or ""
    if detail == "paese":
        return country or city
    parts = [e.district] if detail == "quartiere" and e.district and not _same_name(e.district, city) else []
    parts.append(city)
    if country and not _same_name(country, city):
        parts.append(country)
    return ", ".join(parts)


def build_segments(entries: Sequence[TimelineEntry], args: argparse.Namespace, W: int, H: int, fps: float,
                   title: str, subtitle: str, geo: Optional[LocalItalianGeoDB], media_dir: Optional[str]) -> Tuple[List[Segment], VideoReaderPool]:
    detail = str(getattr(args, "place_detail", "localita") or "localita")
    for e in entries:
        e.display_place = place_label(e, detail)  # solo per il render, non finisce nel manifest
    opts = {"min_photo_dur": args.min_photo_dur, "max_photo_dur": args.max_photo_dur, "vertical_bg": args.vertical_bg,
            "vertical_crop": args.vertical_crop, "straighten": True, "video_sharpness": args.video_sharpness}
    if any(e.include and e.kind == "photo" and e.adj_skin > 0 for e in entries) and not face_finder(args.offline).available:
        LOG.warning("Visi non ammorbiditi: manca il rilevatore di volti")
    overlay = OverlayCache(W, H)
    pool = VideoReaderPool(2)
    segs: List[Segment] = []
    inc = [e for e in entries if e.include]
    lines = [(title or "Le nostre vacanze", max(28, H // 11), True, (255, 255, 255))]
    if subtitle:
        lines.append((subtitle, max(18, H // 26), False, (200, 200, 205)))
    segs.append(SlideSegment(W, H, TITLE_DUR, lines, fade_in=1.6))
    idx = 0
    for e in inc:
        if e.kind == "photo":
            segs.append(PhotoSegment(e, W, H, idx, opts, overlay, media_dir))
            idx += 1
        elif e.kind == "video":
            if e.width <= 0 or e.height <= 0:
                fr = probe_video_upright_frame(e.resolved_path(media_dir))
                if fr is None:
                    LOG.warning("Video saltato (non decodificabile): %s", e.path)
                    continue
                e.height, e.width = fr.shape[:2]
            segs.append(VideoSegment(e, W, H, fps, opts, overlay, pool, media_dir))
        elif e.kind == "map" and (e.map_manual or not args.no_map) and (e.map_from or e.map_to):
            segs.append(MapSegment(e, W, H, geo, args.offline))
    st = trip_stats(entries, args.map_min_items)
    stats = f"{fmt_km_it(st['km'])} percorsi • {st['stops']} tappe • {st['photos']} foto • {st['videos']} video"
    end_lines = [(title or "Fine", max(24, H // 16), True, (255, 255, 255)), (stats, max(16, H // 30), False, (210, 210, 215))]
    segs.append(SlideSegment(W, H, END_DUR, end_lines, fade_in=1.0, fade_out=1.4))
    return segs, pool


def run_render(entries: List[TimelineEntry], args: argparse.Namespace, title: str, subtitle: str,
               geo: Optional[LocalItalianGeoDB], media_dir: Optional[str]) -> Path:
    from moviepy import VideoClip
    youtube = False
    if args.preview:
        H = int(getattr(args, "preview_res", 720) or 720)
        W, fps = H * 16 // 9, 15.0
    else:
        W, H, youtube = output_size(args)
        fps = float(args.fps)
    W -= W % 2
    H -= H % 2
    out = Path(args.output).expanduser()
    if args.preview and not args.output_explicit:
        out = out.with_name(out.stem + "_preview.mp4")
    out = out.resolve()
    music_files = list_music_files(args.music_dir)
    tracks = load_music_tracks(music_files, trim=not args.no_trim_silence) if music_files else []
    segs, pool = build_segments(entries, args, W, H, fps, title, subtitle, geo, media_dir)
    comp = TimelineCompositor(segs, W, H)
    LOG.info("Timeline: %d segmenti, durata %s; musica %s", len(segs), fmt_hms(comp.total), fmt_hms(music_total_duration(tracks)))
    if tracks and not args.no_beat_sync:
        mix = music_mixdown(tracks, comp.total + 5)
        beats = detect_bass_beats(mix.mean(axis=1))
        moved = beat_sync_segments(comp, beats)
        LOG.info("Beat-sync: %d beat rilevati, %d transizioni allineate", len(beats), moved)
    total = comp.total
    # audio dei video (ducking della musica)
    video_audio: List[Tuple[float, np.ndarray]] = []
    if not args.no_video_audio:
        for s in segs:
            if isinstance(s, VideoSegment) and s.entry.has_audio:
                a = extract_audio_array(s.path, s.entry.video_start, s.duration)
                if a is not None:
                    video_audio.append((s.start, a * float(args.video_audio_volume)))
    audio = build_audio_clip(tracks, total, video_audio, duck_level=args.duck_level)
    clip = VideoClip(frame_function=comp.make_frame, duration=total).with_audio(audio)
    work = Path(tempfile.mkdtemp(prefix="montaggio_"))
    try:
        wav = work / "audio.wav"
        write_wav(wav, audio_clip_to_array(audio, total))
        meta = None
        chapters = build_chapters(comp)
        if not args.no_chapters:
            meta = work / "chapters.txt"
            write_ffmetadata(meta, chapters, total, title)
        codec = "libx264" if args.preview else detect_encoder(args.cpu)
        preset = "ultrafast" if args.preview else args.preset
        try:
            encode_mp4(clip, out, W, H, fps, total, wav, meta, codec, preset, args.preview, youtube)
        except RuntimeError as e:
            if codec == "libx264":
                raise
            LOG.warning("Encoder GPU %s fallito (%s): ripiego su libx264", codec, str(e)[:200])
            pool.close_all()
            encode_mp4(clip, out, W, H, fps, total, wav, meta, "libx264", args.preset, args.preview, youtube)
        if not args.no_chapters:
            txt = out.with_name(out.stem + "_capitoli.txt")
            write_chapters_txt(txt, chapters)
            LOG.info("Capitoli: %s", txt)
    finally:
        pool.close_all()
        shutil.rmtree(work, ignore_errors=True)
    size = out.stat().st_size / 1e6 if out.exists() else 0
    LOG.info("Video creato: %s (%.1f MB, %s)", out, size, fmt_hms(total))
    print(f"[OUTPUT] {out}", flush=True)
    return out


# =============================================================================
#  CLI
# =============================================================================
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="montaggio_vacanze.py", description="Crea automaticamente il video MP4 delle vacanze.",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    g = p.add_argument_group("Ingressi / uscita")
    g.add_argument("--media-dir", help="cartella foto/video (con le sottocartelle, salvo --no-recursive)")
    g.add_argument("--no-recursive", action="store_true", help="non leggere le sottocartelle della cartella media")
    g.add_argument("--include-raw", action="store_true", help="carica anche le foto RAW (CR2, NEF, ARW, DNG...) senza JPEG gemello")
    g.add_argument("--music-dir", help="cartella (o file) MP3 per la colonna sonora")
    g.add_argument("-o", "--output", default="vacanze.mp4", help="file MP4 di uscita")
    g.add_argument("--title", default="", help="titolo della slide iniziale")
    g.add_argument("--subtitle", default=None, help="sottotitolo (default: periodo del viaggio)")
    g = p.add_argument_group("Durate")
    g.add_argument("--min-photo-dur", type=float, default=3.0)
    g.add_argument("--max-photo-dur", type=float, default=5.0)
    g.add_argument("--max-video-dur", type=float, default=10.0, help="durata massima per video (0 = intero)")
    g.add_argument("--no-highlights", action="store_true", help="non cercare i momenti migliori nei video lunghi")
    g = p.add_argument_group("Analisi")
    g.add_argument("--keep-duplicates", action="store_true", help="disattiva deduplicazione e priorita' video")
    g.add_argument("--no-straighten", action="store_true", help="non raddrizzare l'orizzonte")
    g.add_argument("--no-fix-anomalies", action="store_true", help="segnala ma non correggere i teletrasporti")
    g.add_argument("--offline", action="store_true", help="nessuna query OSM / download POI e mappe online")
    g.add_argument("--name-match", choices=list(NAME_MATCH_MODES), default="strict",
                   help="abbinamento foto/video per nome simile: strict = solo stessa cartella e stesso dispositivo con "
                        "GPS/orari compatibili; loose = basta il nome (vecchio comportamento); off = mai")
    g.add_argument("--date-from", metavar="DATA", help="filtro media: solo dal giorno/ora (YYYY-MM-DD o YYYY-MM-DDTHH:MM), salvato nel manifest")
    g.add_argument("--date-to", metavar="DATA", help="filtro media: solo fino al giorno/ora (incluso), salvato nel manifest")
    g.add_argument("--exclude-day", action="append", default=[], metavar="YYYY-MM-DD", help="filtro media: escludi un giorno (ripetibile)")
    g.add_argument("--time-offset", action="append", default=[], metavar="DISPOSITIVO=OFFSET",
                   help="corregge l'orologio sbagliato di una fotocamera: sposta tutti i suoi file, es. "
                        "\"Canon EOS 200D=+1h\" o \"GoPro HERO9=-0:42\" (ripetibile; salvato nel manifest)")
    g.add_argument("--infer-location-min", type=float, default=120.0,
                   help="minuti entro cui un media senza GPS eredita il luogo da un media dello stesso dispositivo")
    g.add_argument("--infer-location-other-min", type=float, default=20.0,
                   help="minuti entro cui eredita il luogo da un media di un ALTRO dispositivo (0 = mai)")
    g = p.add_argument_group("Mappe e grafica")
    g.add_argument("--no-map", action="store_true")
    g.add_argument("--map-min-items", type=int, default=3, help="media minimi perche' una citta' sia una tappa")
    g.add_argument("--map-min-km", type=float, default=30.0, help="distanza minima tra tappe per la mappa")
    g.add_argument("--vertical-bg", choices=["dark", "blur", "black"], default="blur")
    g.add_argument("--place-detail", choices=list(PLACE_DETAIL_LEVELS), default="localita",
                   help="dettaglio del luogo nel video: localita (luogo+quartiere+citta+paese), quartiere, citta, paese")
    g.add_argument("--vertical-crop", type=float, default=0.12, help="crop sopra/sotto dei video verticali")
    g.add_argument("--video-sharpness", choices=list(VIDEO_SHARPNESS), default="normale",
                   help="nitidezza aggiunta ai video, piu' forte quando vengono ingranditi (le foto non cambiano)")
    g.add_argument("--no-chapters", action="store_true")
    g = p.add_argument_group("Audio")
    g.add_argument("--no-trim-silence", action="store_true")
    g.add_argument("--no-beat-sync", action="store_true")
    g.add_argument("--no-video-audio", action="store_true", help="ignora l'audio dei video")
    g.add_argument("--video-audio-volume", type=float, default=1.0)
    g.add_argument("--duck-level", type=float, default=0.3, help="volume musica durante i video con audio")
    g = p.add_argument_group("Rendering")
    g.add_argument("--format", dest="output_format", choices=list(OUTPUT_FORMATS), default="",
                   help="formato del video finale: 1080p, 2k (2560x1440), 4k (3840x2160), youtube (4K con le impostazioni "
                        "consigliate da YouTube per il caricamento); vince su --resolution")
    g.add_argument("--resolution", default="1920x1080", help="risoluzione libera LxA, usata se manca --format")
    g.add_argument("--fps", type=float, default=30.0)
    g.add_argument("--cpu", action="store_true", help="forza libx264 (niente encoder GPU)")
    g.add_argument("--preset", default="medium", help="preset libx264")
    g.add_argument("--preview", action="store_true", help="anteprima 15fps ultrafast (default 1280x720)")
    g.add_argument("--preview-res", type=int, choices=[360, 720], default=720,
                   help="altezza dell'anteprima: 720 (1280x720) o 360 (640x360, piu' rapida)")
    g = p.add_argument_group("Manifest e debug")
    g.add_argument("--dry-run", action="store_true", help="solo analisi + manifest, niente video")
    g.add_argument("--export-manifest", metavar="JSON", help="salva il manifest dell'analisi")
    g.add_argument("--from-manifest", metavar="JSON", help="renderizza da un manifest (anche modificato con la web app)")
    g.add_argument("--reanalyze-manifest", metavar="JSON",
                   help="rianalizza i media di un manifest e aggiorna i nomi dei luoghi senza cambiare la timeline: selezione, "
                        "durate, ordine, mappe e modifiche fatte a mano restano")
    g.add_argument("--new-timeline", metavar="JSON",
                   help="propone una nuova timeline automatica per un progetto e la salva in un nuovo file _V2.json, _V3.json... "
                        "(o in --export-manifest); il progetto originale non viene toccato")
    g.add_argument("--refresh-manifest", metavar="JSON",
                   help="aggiorna la lista foto/video di un manifest senza rianalizzare tutto: ritrova i file rinominati o "
                        "spostati, rilegge solo quelli modificati, aggiunge i nuovi e toglie quelli eliminati; poi esce")
    g.add_argument("--debug", action="store_true")
    g.add_argument("--log-file", nargs="?", const="", default=None, metavar="PERCORSO",
                   help="scrive il log su file (default: <output>.log)")
    g.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    return p


def setup_logging(args: argparse.Namespace) -> None:
    level = logging.DEBUG if args.debug else logging.INFO
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if args.log_file is not None:
        lf = Path(args.log_file) if args.log_file else Path(args.output).with_suffix(".log")
        lf.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(lf, encoding="utf-8"))
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    LOG.handlers.clear()
    for h in handlers:
        h.setFormatter(fmt)
        LOG.addHandler(h)
    LOG.setLevel(level)
    LOG.propagate = False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    raw = list(argv) if argv is not None else sys.argv[1:]
    args.output_explicit = any(a in ("-o", "--output") or a.startswith("--output=") for a in raw)
    setup_logging(args)
    t0 = time.time()
    LOG.info("%s %s  (Python %s, OpenCV %s, %s)", APP_NAME, APP_VERSION, platform.python_version(), cv2.__version__, platform.system())
    geo: Optional[LocalItalianGeoDB] = None
    title = args.title
    subtitle = args.subtitle
    try:
        if args.refresh_manifest or args.reanalyze_manifest:
            refresh_manifest(Path(args.reanalyze_manifest or args.refresh_manifest), args, parser, reanalyze=bool(args.reanalyze_manifest))
            LOG.info("Lista aggiornata in %s", fmt_hms(time.time() - t0))
            return 0
        if args.new_timeline:
            prepare_new_timeline(args, parser)
            title, subtitle = args.title, args.subtitle
        if args.from_manifest:
            man = load_manifest(Path(args.from_manifest))
            apply_options_to_args(args, man.get("options") or {}, parser)
            if not args.media_dir:
                args.media_dir = man.get("media_dir") or None
            if not args.music_dir:
                args.music_dir = man.get("music_dir") or None
            if not args.output_explicit and man.get("output"):
                args.output = man["output"]
            title = title or man.get("title", "")
            if subtitle is None:
                subtitle = man.get("subtitle") or None
            entries = man["entries"]
            if apply_time_corrections(entries, man.get("time_offsets") or {}, man.get("time_ranges")):
                entries = sort_timeline(entries)
                LOG.info("Orari corretti secondo le impostazioni del manifest: timeline riordinata")
            hit = apply_media_filter(entries, media_filter_with_args(man.get("media_filter"), args))
            if hit:
                LOG.info("Filtro media: esclusi %d elementi (%d foto, %d video)", len(hit),
                         sum(1 for e in hit if e.kind == "photo"), sum(1 for e in hit if e.kind == "video"))
            nmap = drop_orphan_auto_maps(entries)
            if nmap:
                LOG.info("Saltate %d mappe automatiche rimaste senza media prima o dopo", nmap)
            LOG.info("Manifest %s: %d elementi (%d inclusi)", args.from_manifest, len(entries), sum(e.include for e in entries))
            geo = LocalItalianGeoDB(offline=args.offline, auto_download=False)
            music_meta = man.get("music") or []
        else:
            if not args.media_dir:
                parser.error("serve --media-dir oppure --from-manifest")
            entries, music_meta, geo = run_analysis(args)
            if args.export_manifest or args.dry_run:
                mpath = Path(args.export_manifest) if args.export_manifest else Path(args.output).with_name(Path(args.output).stem + "_manifest.json")
                if subtitle is None:
                    subtitle = period_subtitle([e.dt for e in entries if e.include and e.dt and e.kind != "map"])
                args.subtitle = subtitle
                extra: Dict[str, Any] = {"time_offsets": dict(getattr(args, "time_offsets", None) or {})}
                if getattr(args, "time_ranges", None):
                    extra["time_ranges"] = args.time_ranges
                if getattr(args, "media_filter", None):
                    extra["media_filter"] = args.media_filter
                places = load_custom_places(Path(args.new_timeline or args.export_manifest) if args.new_timeline or args.export_manifest else None)
                if places:
                    extra["custom_places"] = places  # luoghi aggiunti a mano per le mappe: sopravvivono alla ri-analisi
                export_manifest(mpath, entries, args, music_meta, extra=extra)
                print(f"[MANIFEST] {mpath.resolve()}", flush=True)
            if args.dry_run:
                st = trip_stats(entries, args.map_min_items)
                LOG.info("Dry-run completato in %s: %d foto, %d video, %d mappe incluse; %s, %d tappe", fmt_hms(time.time() - t0),
                         st["photos"], st["videos"], sum(1 for e in entries if e.kind == "map" and e.include), fmt_km_it(st["km"]), st["stops"])
                return 0
        if subtitle is None:
            subtitle = period_subtitle([e.dt for e in entries if e.include and e.dt and e.kind != "map"])
        if not any(e.include and e.kind in ("photo", "video") for e in entries):
            LOG.error("Nessun media incluso: niente da renderizzare")
            return 2
        run_render(entries, args, title, subtitle or "", geo, args.media_dir)
        LOG.info("Completato in %s", fmt_hms(time.time() - t0))
        return 0
    except KeyboardInterrupt:
        LOG.warning("Interrotto dall'utente")
        return 130


if __name__ == "__main__":
    sys.exit(main())
