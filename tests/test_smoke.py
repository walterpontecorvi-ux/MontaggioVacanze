# -*- coding: utf-8 -*-
"""Test automatici di verifica di MontaggioVacanze & Manifest Studio.

Eseguire con:  .venv/bin/python -m pytest -q tests/
Non richiedono rete: modelli ONNX, GeoNames e Natural Earth non vengono scaricati (modalita' offline).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import py_compile
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_CACHE = Path(tempfile.mkdtemp(prefix="mv_test_cache_"))
os.environ["MONTAGGIO_CACHE_DIR"] = str(_CACHE)  # cache isolata: nessun download reale
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import montaggio_vacanze as mv  # noqa: E402
import manifest_editor_web as web  # noqa: E402

import cv2  # noqa: E402  (importato dopo mv, che imposta OPENCV_LOG_LEVEL)


# -----------------------------------------------------------------------------
#  1. Import, sintassi e compatibilita' OpenCV 4/5
# -----------------------------------------------------------------------------
def test_syntax_and_import():
    for f in ("montaggio_vacanze.py", "manifest_editor_web.py", "tests/test_smoke.py"):
        py_compile.compile(str(ROOT / f), doraise=True)
    assert os.environ.get("OPENCV_LOG_LEVEL") == "ERROR"
    assert mv.APP_VERSION and hasattr(web, "ManifestHandler")
    assert Path(mv.get_ffmpeg_exe()).exists()
    assert mv.CACHE_ROOT == _CACHE


def test_scripts_are_executable_and_help_works():
    for f in ("montaggio_vacanze.py", "manifest_editor_web.py", "setup_venv.sh", "install_systemd_service.sh"):
        assert os.access(ROOT / f, os.X_OK), f"{f} non eseguibile"
    r = subprocess.run([sys.executable, str(ROOT / "montaggio_vacanze.py"), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "--from-manifest" in r.stdout
    r = subprocess.run(["bash", str(ROOT / "install_systemd_service.sh"), "--print"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "ExecStart=" in r.stdout and "manifest_editor_web.py" in r.stdout


def test_face_detector_without_cascade_classifier(monkeypatch):
    """OpenCV 5 non ha cv2.CascadeClassifier: il detector deve inizializzarsi senza errori."""
    monkeypatch.delattr(cv2, "CascadeClassifier", raising=False)
    det = mv.YuNetSmileFaceDetector(models_dir=_CACHE / "nomodels", offline=True)
    assert det.haar_face is None
    img = np.full((240, 320, 3), 128, np.uint8)
    assert det.detect(img) == [] or det.available


def test_animal_detector_offline_is_safe():
    det = mv.AnimalDetectorONNX(models_dir=_CACHE / "nomodels", offline=True)
    assert det.animal_prob(np.zeros((64, 64, 3), np.uint8)) == 0.0


# -----------------------------------------------------------------------------
#  2. apply_photo_edits_and_enhance + transform_face_coords_for_rot
# -----------------------------------------------------------------------------
def _marker_image(w=400, h=300, cx=0.2, cy=0.3):
    img = np.full((h, w, 3), 90, np.uint8)
    x, y = int(cx * w), int(cy * h)
    img[y - 8:y + 8, x - 8:x + 8] = (255, 0, 0)
    return img


def _red_centroid(img):
    m = (img[:, :, 0] > 200) & (img[:, :, 1] < 60) & (img[:, :, 2] < 60)
    ys, xs = np.nonzero(m)
    return xs.mean() / img.shape[1], ys.mean() / img.shape[0]


@pytest.mark.parametrize("rot", [90, 180, 270])
def test_rotation_moves_face_coords(rot):
    img = _marker_image()
    fc, fb = [0.2, 0.3], [0.18, 0.27, 0.04, 0.06]
    out, fc2, fb2 = mv.apply_photo_edits_and_enhance(img, {"rotate_deg": rot, "adj_auto": False}, fc, fb)
    if rot in (90, 270):
        assert out.shape[:2] == (img.shape[1], img.shape[0])
    else:
        assert out.shape == img.shape
    rx, ry = _red_centroid(out)
    assert abs(rx - fc2[0]) < 0.03 and abs(ry - fc2[1]) < 0.03, (rot, (rx, ry), fc2)
    assert fb2[0] <= fc2[0] <= fb2[0] + fb2[2] and fb2[1] <= fc2[1] <= fb2[1] + fb2[3]


def test_transform_face_coords_roundtrip():
    fc, fb = [0.13, 0.71], [0.1, 0.6, 0.06, 0.2]
    c, b = fc, fb
    for _ in range(4):
        c, b = mv.transform_face_coords_for_rot(c, b, 90)
    assert np.allclose(c, fc) and np.allclose(b, fb)
    c90, _ = mv.transform_face_coords_for_rot(fc, None, 90)
    c270, _ = mv.transform_face_coords_for_rot(c90, None, 270)
    assert np.allclose(c270, fc)


def test_shadows_brighten_darks_not_highlights():
    grad = np.tile(np.linspace(0, 255, 256, dtype=np.uint8), (32, 1))
    img = np.dstack([grad] * 3)
    out, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_shadows": 1.0, "adj_auto": False})
    dark_gain = out[:, 20:40].astype(int).mean() - img[:, 20:40].astype(int).mean()
    hi_gain = out[:, 240:256].astype(int).mean() - img[:, 240:256].astype(int).mean()
    assert dark_gain > 40, dark_gain
    assert abs(hi_gain) <= 2, hi_gain
    out_neg, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_shadows": -0.5, "adj_auto": False})
    assert out_neg[:, 30:60].mean() < img[:, 30:60].mean()


def test_shotwell_sliders():
    rng = np.random.default_rng(0)
    img = rng.integers(60, 190, (120, 160, 3), dtype=np.uint8)
    base = {"adj_auto": False}
    exp, _, _ = mv.apply_photo_edits_and_enhance(img, {**base, "adj_exposure": 0.8})
    assert exp.mean() > img.mean() + 15
    con, _, _ = mv.apply_photo_edits_and_enhance(img, {**base, "adj_contrast": 0.8})
    assert con.astype(float).std() > img.astype(float).std() * 1.2
    sat, _, _ = mv.apply_photo_edits_and_enhance(img, {**base, "adj_saturation": -1.0})
    assert sat.astype(float).std(axis=2).mean() < 1.5
    warm, _, _ = mv.apply_photo_edits_and_enhance(img, {**base, "adj_temperature": 1.0})
    assert warm[:, :, 0].mean() > img[:, :, 0].mean() and warm[:, :, 2].mean() < img[:, :, 2].mean()
    same, _, _ = mv.apply_photo_edits_and_enhance(img, {**base})
    assert np.array_equal(same, img)  # adj_auto False e nessun cursore: nessuna elaborazione
    auto, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_auto": True})
    assert auto.shape == img.shape and not np.array_equal(auto, img)
    v1, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_auto": None}, is_v1=True)
    assert np.array_equal(v1, img)  # le *_v1 non ricevono il polish automatico
    entry = mv.TimelineEntry.from_dict({"rotate_deg": 450, "adj_shadows": 5, "straighten_deg": 40})
    assert entry.rotate_deg == 90 and entry.adj_shadows == 1.0 and entry.straighten_deg == 15.0


def test_straighten_crop_has_no_black_borders():
    img = np.full((300, 400, 3), 200, np.uint8)
    out, _, _ = mv.apply_photo_edits_and_enhance(img, {"straighten_deg": 6.0, "adj_auto": False})
    assert out.min() >= 190, out.min()
    assert out.shape[0] < 300 and out.shape[1] < 400
    assert abs(out.shape[1] / out.shape[0] - 400 / 300) < 0.02


# -----------------------------------------------------------------------------
#  3. estimate_horizon_tilt_deg (reshape(-1, 4) per OpenCV 4 e 5)
# -----------------------------------------------------------------------------
def _horizon(tilt_deg, w=900, h=600):
    img = np.zeros((h, w, 3), np.uint8)
    img[:] = (90, 150, 220)
    dy = np.tan(np.radians(tilt_deg)) * w
    pts = np.array([[0, h * 0.55 - dy / 2], [w, h * 0.55 + dy / 2], [w, h], [0, h]], np.int32)
    cv2.fillPoly(img, [pts], (40, 90, 40))
    return img


def test_horizon_tilt_estimation():
    est = mv.estimate_horizon_tilt_deg(_horizon(4.0))
    assert abs(est - 4.0) < 0.6, est
    fixed = mv.rotate_and_crop_safe(_horizon(4.0), est)
    assert abs(mv.estimate_horizon_tilt_deg(fixed)) < 0.7
    assert mv.estimate_horizon_tilt_deg(_horizon(0.0)) == 0.0
    assert mv.estimate_horizon_tilt_deg(_horizon(12.0)) == 0.0  # oltre 7.5 gradi: non toccare
    assert mv.estimate_horizon_tilt_deg(_horizon(-3.0)) == pytest.approx(-3.0, abs=0.6)


@pytest.mark.parametrize("shape", ["cv4", "cv5"])
def test_houghlinesp_reshape_compat(monkeypatch, shape):
    real = cv2.HoughLinesP

    def fake(*a, **k):
        lines = real(*a, **k)
        if lines is None:
            return None
        flat = np.asarray(lines).reshape(-1, 4)
        return flat.reshape(-1, 1, 4) if shape == "cv4" else flat

    def no_lsd(*a, **k):
        raise cv2.error("LSD non disponibile")

    monkeypatch.setattr(cv2, "createLineSegmentDetector", no_lsd)
    monkeypatch.setattr(cv2, "HoughLinesP", fake)
    assert abs(mv.estimate_horizon_tilt_deg(_horizon(3.0)) - 3.0) < 0.6


# -----------------------------------------------------------------------------
#  4. Coerenza spazio-temporale: teletrasporto ping-pong
# -----------------------------------------------------------------------------
def _e(name, t, lat, lon, kind="photo"):
    e = mv.TimelineEntry(id=name, kind=kind, path=f"/x/{name}", lat=lat, lon=lon, prefix=mv.file_prefix(name), timestamp_source="exif")
    e.set_dt(t)
    return e


def test_teleport_pingpong_is_reanchored():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    roma = (41.9028, 12.4964)
    parigi = (48.8566, 2.3522)
    ents = [
        _e("r1.jpg", t0, *roma),
        _e("r2.jpg", t0 + dt.timedelta(minutes=30), *roma),
        _e("bad.jpg", t0 + dt.timedelta(hours=1), *parigi),  # Parigi tra due foto di Roma
        _e("r3.jpg", t0 + dt.timedelta(hours=2), *roma),
        _e("p1.jpg", t0 + dt.timedelta(days=3, hours=1), parigi[0] + 0.01, parigi[1]),
        _e("p2.jpg", t0 + dt.timedelta(days=3, hours=2), parigi[0], parigi[1] + 0.01),
        _e("p3.jpg", t0 + dt.timedelta(days=3, hours=3), *parigi),
    ]
    mv.validate_and_fix_spatiotemporal_coherency(ents, fix=True)
    bad = ents[2]
    assert bad.dt == dt.datetime(2026, 7, 13, 12, 0), bad.dt  # mediana del cluster di Parigi
    assert bad.timestamp_source == "reanchored" and "teletrasporto" in bad.note
    assert ents[0].dt == t0 and ents[3].dt == t0 + dt.timedelta(hours=2)


def test_teleport_no_fix_only_warns():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    ents = [_e("a.jpg", t0, 41.9, 12.5), _e("b.jpg", t0 + dt.timedelta(hours=1), 45.46, 9.19),
            _e("c.jpg", t0 + dt.timedelta(hours=2), 41.9, 12.5), _e("d.jpg", t0 + dt.timedelta(days=1), 45.47, 9.19)]
    before = ents[1].timestamp
    mv.validate_and_fix_spatiotemporal_coherency(ents, fix=False)
    assert ents[1].timestamp == before and "⚠" in ents[1].note


def test_twin_photo_video_alignment():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    ph = _e("IMG_0001.HEIC", t0, 41.9, 12.5)
    vd = _e("IMG_0001.MOV", t0 + dt.timedelta(hours=5), None, None, kind="video")
    vd.timestamp_source = "creation_time"  # orario video inaffidabile (esportazione / AirDrop)
    mv.validate_and_fix_spatiotemporal_coherency([ph, vd], fix=True)
    assert vd.dt == t0 and vd.has_gps and vd.location_source == "gemello"


def _src(name, t, lat, lon, folder, device, kind="photo", src="exif"):
    e = mv.TimelineEntry(id=folder + name, kind=kind, path=f"/x/{folder}/{name}", rel_path=f"{folder}/{name}",
                         lat=lat, lon=lon, prefix=mv.file_prefix(name), timestamp_source=src, device=device)
    e.set_dt(t)
    return e


def test_same_name_from_different_sources_is_not_a_twin():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    # stesso nome IMG_0001 ma da due telefoni diversi: nessuna correzione di orario/GPS
    ph = _src("IMG_0001.HEIC", t0, 41.9, 12.5, "walter", "Apple iPhone 13")
    vd = _src("IMG_0001.MOV", t0 + dt.timedelta(hours=5), None, None, "anna", "Samsung SM-S911B", "video", "creation_time")
    mv.validate_and_fix_spatiotemporal_coherency([ph, vd], fix=True)
    assert vd.dt == t0 + dt.timedelta(hours=5) and not vd.has_gps and vd.timestamp_source == "creation_time"
    # stessa cartella ma dispositivi diversi
    vd2 = _src("IMG_0001.MOV", t0 + dt.timedelta(hours=5), None, None, "walter", "Samsung SM-S911B", "video", "creation_time")
    assert not mv.name_twin_match(ph, vd2)[0]
    # stesso dispositivo/cartella ma orari entrambi affidabili e distanti: scatti diversi
    vd3 = _src("IMG_0001.MOV", t0 + dt.timedelta(days=2), None, None, "walter", "Apple iPhone 13", "video", "quicktime_creationdate")
    assert not mv.name_twin_match(ph, vd3)[0]
    # GPS lontani
    vd4 = _src("IMG_0001.MOV", t0 + dt.timedelta(hours=5), 45.46, 9.19, "walter", "Apple iPhone 13", "video", "creation_time")
    assert not mv.name_twin_match(ph, vd4)[0]
    # vero gemello (Live Photo): stessa cartella e dispositivo, orario video inaffidabile
    vd5 = _src("IMG_0001.MOV", t0 + dt.timedelta(hours=5), None, None, "walter", "Apple iPhone 13", "video", "creation_time")
    assert mv.name_twin_match(ph, vd5)[0]
    # modalita' loose = vecchio comportamento, off = mai
    assert mv.name_twin_match(ph, vd, "loose")[0] and not mv.name_twin_match(ph, vd5, "off")[0]
    assert mv.device_label("Apple", "iPhone 13") == "Apple iPhone 13"
    assert mv.device_label(b"samsung\x00", "samsung SM-S911B") == "samsung SM-S911B"


def test_dedup_does_not_drop_photos_of_other_sources_with_same_name():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    p = _src("IMG_0002.jpg", t0, 1, 1, "anna", "Samsung SM-S911B")
    v = _src("IMG_0002.mov", t0 + dt.timedelta(hours=3), 1, 1, "walter", "Apple iPhone 13", "video", "quicktime_creationdate")
    a = _src("IMG_0003.jpg", t0, 1, 1, "anna", "Samsung SM-S911B")
    a1 = _src("IMG_0003_v1.jpg", t0, 1, 1, "walter", "Apple iPhone 13")
    a1.is_v1 = True
    p.dhash, v.dhash, a.dhash, a1.dhash = "0" * 16, "f" * 16, "00ff00ff00ff00ff", "ff00ff00ff00ff00"
    mv.deduplicate_entries([p, v, a, a1])
    assert p.include and v.include and a.include and a1.include
    mv.deduplicate_entries([p, v, a, a1], name_match="loose")  # vecchio comportamento
    assert not p.include and not a.include


def test_location_inferred_prefers_same_device_and_close_time():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    mine = _src("IMG_0100.jpg", t0, 41.9, 12.5, "walter", "Apple iPhone 13")
    mine.location_name, mine.city_name = "Roma, Italia", "Roma"
    other = _src("20260710_1050.jpg", t0 + dt.timedelta(minutes=50), 43.77, 11.25, "anna", "Samsung SM-S911B")
    other.location_name, other.city_name = "Firenze, Italia", "Firenze"
    timed = [mine, other]
    # senza GPS, stesso iPhone, 60 min dopo: preferisce l'iPhone (Roma) anche se il Samsung e' piu' vicino nel tempo
    x = _src("IMG_0101.jpg", t0 + dt.timedelta(minutes=60), None, None, "walter", "Apple iPhone 13")
    near, label = mv.infer_location_from_time(x, timed)
    assert near is mine and label == "stessa sorgente"
    # dispositivo diverso da entrambi: solo entro 20 minuti
    y = _src("DSC_0001.jpg", t0 + dt.timedelta(minutes=65), None, None, "nikon", "Nikon Z50")
    near, label = mv.infer_location_from_time(y, timed)
    assert near is other and label == "altra sorgente"
    z = _src("DSC_0002.jpg", t0 + dt.timedelta(minutes=100), None, None, "nikon", "Nikon Z50")
    assert mv.infer_location_from_time(z, timed) is None
    assert mv.infer_location_from_time(z, timed, other_min=0) is None

    class FakeGeo:
        def lookup(self, lat, lon, accuracy_m=None):
            return {"location_name": f"{lat}", "city_name": "C", "country": "Italia", "district": "D", "subdivision": ""}

    ents = [mine, other, x, y, z]
    mv.geolocate_entries(ents, FakeGeo())
    assert mine.location_source == "gps" and x.location_source == "dedotto_tempo" and "≈" in x.note
    assert x.district == "D" and z.location_source == "" and not z.location_name


def test_parse_nominatim_reverse_italian_fields():
    roma = {"category": "tourism", "type": "attraction", "name": "Colosseum", "namedetails": {"name": "Colosseo", "name:it": "Colosseo"},
            "boundingbox": ["41.8890", "41.8915", "12.4908", "12.4940"],
            "address": {"tourism": "Colosseo", "road": "Piazza del Colosseo", "quarter": "Celio", "suburb": "Rione Monti",
                        "city_district": "Municipio Roma I", "city": "Roma", "county": "Roma Capitale", "country": "Italia",
                        "country_code": "it"}}
    r = mv.parse_nominatim_reverse(roma, 41.8902, 12.4922)
    assert r == {"poi": "Colosseo", "district": "Rione Monti", "subdivision": "Municipio Roma I", "city": "Roma",
                 "country": "Italia", "cc": "IT", "poi_wd": ""}
    # suburb usato per il municipio -> spostato in subdivision; POI lontano dal punto -> ignorato
    milano = {"category": "leisure", "type": "park", "name": "Parco Sempione", "boundingbox": ["45.470", "45.475", "9.170", "9.180"],
              "address": {"suburb": "Municipio 1", "neighbourhood": "Brera", "city": "Milano", "country_code": "it"}}
    r = mv.parse_nominatim_reverse(milano, 45.4800, 9.1900)
    assert r["district"] == "Brera" and r["subdivision"] == "Municipio 1" and r["poi"] == "" and r["city"] == "Milano"
    # paesino: comune in 'village', frazione in 'hamlet'
    r = mv.parse_nominatim_reverse({"address": {"hamlet": "Marina di Campo", "village": "Campo nell'Elba", "country_code": "it"}})
    assert r["city"] == "Campo nell'Elba" and r["district"] == "Marina di Campo"
    # fuori dai centri: la frazione diventa la localita'
    r = mv.parse_nominatim_reverse({"address": {"hamlet": "Pian del Lago", "county": "Siena", "country_code": "it"}})
    assert r["city"] == "Pian del Lago" and r["district"] == ""
    # strutture ricettive (B&B, hotel) mai come POI: resta "Quartiere, Roma"
    bnb = {"category": "tourism", "type": "guest_house", "name": "Bed and Breakfast Tuscolano",
           "boundingbox": ["41.8592", "41.8595", "12.5729", "12.5732"],
           "address": {"tourism": "Bed and Breakfast Tuscolano", "road": "Via Giuseppe Saredo", "neighbourhood": "Lamaro",
                       "suburb": "Cinecittà", "city": "Roma", "country": "Italia", "country_code": "it"}}
    r = mv.parse_nominatim_reverse(bnb, 41.8593417, 12.5730383)
    assert r["poi"] == "" and r["district"] == "Cinecittà" and r["city"] == "Roma"
    for nm in ("Bed and Breakfast Tuscolano", "B&B Roma Centro", "Hotel Artis", "Domina Coral Bay Hotel & Resort",
               "51 On Kloofnek Boutique Guest House", "Trevi Palace Luxury Apartments", "Three Cities Inn On The Square",
               "Ostello Bello", "Casa Vacanze Il Sole", "Dorint Park Hotel Bremen Min Stay", "Affittacamere Da Mario"):
        assert mv.is_accommodation_name(nm), nm
    for nm in ("Colosseo", "Villa Ada", "Boulders Beach", "Musei di Villa Torlonia", "Monastero di San Benedetto",
               "Kunsthalle Bremen", "Lago dei Caprioli", "Domina Coral Bay Oasis", "Lion Sands River Lodge"):
        assert not mv.is_accommodation_name(nm), nm


def test_geonames_poi_skips_hotels(tmp_path):
    import sqlite3
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=True)
    geo._init_poi_cache()
    db = sqlite3.connect(str(geo.poi_cache_path))
    db.executemany("INSERT INTO gn_poi VALUES (?,?,?,?,?,?)", [
        (1, "IT", "Hotel Artis", 41.8594, 12.5731, "HTL"),
        (2, "IT", "Bed and Breakfast Tuscolano", 41.8595, 12.5731, "RSRT"),
        (3, "IT", "Parco degli Acquedotti", 41.8560, 12.5700, "PRK")])
    db.execute("INSERT INTO gn_done VALUES ('IT')")
    db.commit()
    db.close()
    assert geo.geonames_poi(41.8593417, 12.5730383, "IT") == "Parco degli Acquedotti"


def test_geodb_uses_nominatim_districts_and_gps_accuracy(tmp_path):
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "geonames_it.sqlite"))
    db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
    db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)", [
        (1, "Rome", "Roma", 41.8919, 12.5113, "PPLC", "IT", "07", 2318895),
        (2, "Trastevere", None, 41.8883, 12.4681, "PPLX", "IT", "07", 40000),
        (3, "Lisbon", "Lisbona", 38.7167, -9.1333, "PPLC", "PT", "14", 517802),
    ])
    db.commit()
    db.close()
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=True)
    # offline: il quartiere GeoNames (PPLX) non diventa il comune, ma il quartiere
    r = geo.lookup(41.8890, 12.4700)
    assert r["city_name"] == "Roma" and r["district"] == "Trastevere" and r["location_name"] == "Trastevere, Roma, Italia"
    # GPS impreciso (>300 m): niente quartiere
    r = geo.lookup(41.8890, 12.4700, accuracy_m=800)
    assert r["location_name"] == "Roma, Italia" and r["district"] == ""
    # con la risposta Nominatim in cache (in italiano) prevalgono i confini OSM
    cache = sqlite3.connect(str(geo.poi_cache_path))
    cell = geo._rev_cell(38.7139, -9.1334)
    cache.execute("INSERT INTO osm_rev VALUES (?,?,?)", (cell, json.dumps({"poi": "Piazza del Commercio", "district": "Baixa",
                  "subdivision": "Santa Maria Maior", "city": "Lisbona", "country": "Portogallo", "cc": "PT"}), "x"))
    cache.commit()
    cache.close()
    r = geo.lookup(38.7139, -9.1334, accuracy_m=10)
    assert r["location_name"] == "Piazza del Commercio • Baixa, Lisbona, Portogallo"
    assert r["city_name"] == "Lisbona" and r["subdivision"] == "Santa Maria Maior"
    r = geo.lookup(38.7139, -9.1334, accuracy_m=150)  # niente POI se la precisione e' > 100 m
    assert r["location_name"] == "Baixa, Lisbona, Portogallo"


def test_dedup_prefers_video_and_v1():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    a = _e("IMG_1.jpg", t0, 1, 1)
    a1 = _e("IMG_1_v1.jpg", t0, 1, 1)
    a1.is_v1 = True
    p = _e("IMG_2.jpg", t0 + dt.timedelta(minutes=5), 1, 1)
    v = _e("IMG_2.mov", t0 + dt.timedelta(minutes=5), 1, 1, kind="video")
    b1, b2 = _e("B1.jpg", t0 + dt.timedelta(hours=1), 1, 1), _e("B2.jpg", t0 + dt.timedelta(hours=1, seconds=20), 1, 1)
    for x in (a, a1, p, v, b1, b2):
        x.dhash = "f0f0f0f0f0f0f0f0"
    b1.quality_score, b2.quality_score = 0.4, 0.8
    mv.deduplicate_entries([a, a1, p, v, b1, b2])
    assert not a.include and a1.include
    assert not p.include and v.include
    assert not b1.include and b2.include


# -----------------------------------------------------------------------------
#  5. Audio sintetico WAV/MP3 + detect_audio_trim_bounds
# -----------------------------------------------------------------------------
def _synth(sr=44100, lead=2.0, body=3.0, tail=1.5):
    t = np.arange(int(sr * body)) / sr
    tone = 0.5 * np.sin(2 * np.pi * 440 * t)
    return np.concatenate([np.zeros(int(sr * lead)), tone, np.zeros(int(sr * tail))]).astype(np.float32)


def test_detect_audio_trim_bounds_array_and_files(tmp_path):
    sr = 44100
    y = _synth(sr)
    s, e = mv.detect_audio_trim_bounds(y, sr)
    assert abs(s - 2.0) < 0.12 and abs(e - 5.0) < 0.12, (s, e)
    wav = tmp_path / "test.wav"
    mv.write_wav(wav, np.stack([y, y], axis=1), sr)
    with wave.open(str(wav)) as w:
        assert w.getnchannels() == 2 and w.getframerate() == sr
    arr = mv.extract_audio_array(wav)
    s2, e2 = mv.detect_audio_trim_bounds(arr)
    assert abs(s2 - 2.0) < 0.12 and abs(e2 - 5.0) < 0.12
    mp3 = tmp_path / "test.mp3"
    r = mv.run_ffmpeg(["-loglevel", "error", "-y", "-i", str(wav), "-c:a", "libmp3lame", "-b:a", "128k", str(mp3)], timeout=60)
    assert r.returncode == 0 and mp3.exists()
    arr3 = mv.extract_audio_array(mp3)
    s3, e3 = mv.detect_audio_trim_bounds(arr3)
    assert abs(s3 - 2.0) < 0.2 and abs(e3 - 5.0) < 0.2, (s3, e3)
    assert abs(mv.probe_audio_duration(mp3) - 6.5) < 0.2
    tracks = mv.load_music_tracks([mp3], trim=True)
    assert abs(tracks[0]["duration"] - 3.0) < 0.3


def test_beats_and_budget():
    sr = 44100
    t = np.arange(sr * 8) / sr
    y = np.zeros_like(t)
    for b in np.arange(0.5, 8, 0.5):
        i = int(b * sr)
        n = int(0.1 * sr)
        y[i:i + n] += np.sin(2 * np.pi * 55 * np.arange(n) / sr) * np.exp(-np.arange(n) / (0.03 * sr))
    beats = mv.detect_bass_beats(y.astype(np.float32), sr)
    assert len(beats) >= 10
    assert np.median(np.diff(beats)) == pytest.approx(0.5, abs=0.06)
    photos = [mv.TimelineEntry(id=f"p{i}", kind="photo", path=f"/p{i}.jpg", quality_score=i / 30) for i in range(30)]
    for i, p in enumerate(photos):
        p.set_dt(dt.datetime(2026, 7, 1 + i // 10, 10, i))
        p.city_name = ["Roma", "Napoli", "Bari"][i // 10]
    info = mv.apply_duration_budget(photos, music_total=60.0, min_photo=3.0, max_photo=5.0)
    kept = [p for p in photos if p.include]
    assert info["dropped"] > 0 and all(3.0 <= p.duration <= 5.0 for p in kept)
    assert {p.city_name for p in kept} == {"Roma", "Napoli", "Bari"}  # selezione stratificata


def test_period_subtitle_and_manifest_roundtrip(tmp_path):
    assert mv.period_subtitle([dt.datetime(2026, 7, 28), dt.datetime(2026, 8, 3)]) == "luglio - agosto 2026"
    e = mv.TimelineEntry(id="x", path="/a.jpg", rotate_deg=90, adj_auto=True, face_center=[0.5, 0.4])
    e2 = mv.TimelineEntry.from_dict(json.loads(json.dumps(e.to_dict())))
    assert e2.rotate_deg == 90 and e2.adj_auto is True and e2.face_center == [0.5, 0.4]


# -----------------------------------------------------------------------------
#  6. Web app: ManifestHandler reale su porta effimera
# -----------------------------------------------------------------------------
@pytest.fixture()
def server(tmp_path):
    wd = tmp_path / "progetti"
    wd.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    from PIL import Image
    Image.fromarray(_marker_image()).save(media / "foto.jpg")
    (wd / "estate.json").write_text(json.dumps({"app": "MontaggioVacanze", "title": "Estate", "media_dir": str(media),
                                                "output": str(wd / "out.mp4"), "entries": [
                                                    {"id": "1", "kind": "photo", "path": str(media / "foto.jpg"), "include": True}]}),
                                    encoding="utf-8")
    (wd / "non_progetto.json").write_text("[1, 2, 3]", encoding="utf-8")
    srv = web.make_server("127.0.0.1", 0, wd)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, wd, media
    srv.shutdown()
    srv.server_close()


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.headers, r.read()


def test_web_index(server):
    base, _, _ = server
    st, hd, body = _get(base + "/")
    assert st == 200 and "text/html" in hd["Content-Type"]
    html = body.decode()
    for s in ("＋ Nuovo Progetto", "🔄 Ri-analizza", "⏱ Adatta foto MP3", "✓ NEL VIDEO", "Forza nel video", "↺ Ruota -90°",
              "✨ Migliora (Auto)", "👁 Originale", "🔄 Ripristina foto originale", "Sovrascrivi", "Usa _v2.mp4", "▶ Apri MP4"):
        assert s in html, s


def test_web_manifests(server):
    base, _, _ = server
    st, _, body = _get(base + "/api/manifests")
    j = json.loads(body)
    assert st == 200 and j["ok"]
    names = [m["name"] for m in j["manifests"]]
    assert names == ["estate.json"]
    assert j["manifests"][0]["included"] == 1


def test_web_browse(server):
    base, wd, media = server
    st, _, body = _get(base + "/api/browse?kind=media&path=" + urllib.request.quote(str(media.parent)))
    j = json.loads(body)
    assert st == 200 and j["ok"]
    assert {d["name"] for d in j["dirs"]} >= {"media", "progetti"}
    assert any("Home" in s["label"] for s in j["shortcuts"]) and any("Progett" in s["label"] for s in j["shortcuts"])
    st, _, body = _get(base + "/api/browse?kind=media&path=" + urllib.request.quote(str(media)))
    assert json.loads(body)["counts"]["media"] == 1
    (wd / "vecchio.mp4").write_bytes(b"\x00" * 2048)
    st, _, body = _get(base + "/api/browse?kind=output&path=" + urllib.request.quote(str(wd)))
    assert [m["name"] for m in json.loads(body)["mp4s"]] == ["vecchio.mp4"]


def test_web_check_output_and_video_range(server):
    base, wd, _ = server
    st, _, body = _get(base + "/api/check-output?path=" + urllib.request.quote(str(wd / "nuovo.mp4")))
    j = json.loads(body)
    assert st == 200 and j["exists"] is False
    (wd / "out.mp4").write_bytes(bytes(range(256)) * 4096)
    st, _, body = _get(base + "/api/check-output?path=" + urllib.request.quote(str(wd / "out.mp4")))
    j = json.loads(body)
    assert j["exists"] is True and j["v2_path"].endswith("out_v2.mp4") and float(j["size_mb"]) > 0.9
    st, hd, part = _get(base + j["url"], headers={"Range": "bytes=10-19"})
    assert st == 206 and part == bytes(range(10, 20)) and hd["Content-Range"].startswith("bytes 10-19/")


def test_web_thumb_with_edits_and_save(server):
    base, wd, media = server
    p = urllib.request.quote(str(media / "foto.jpg"))
    st, hd, body = _get(base + f"/api/thumb?path={p}&size=200&rotate_deg=90&adj_shadows=0.5&adj_auto=false")
    assert st == 200 and hd["Content-Type"] == "image/jpeg"
    from PIL import Image
    import io
    im = Image.open(io.BytesIO(body))
    assert im.size[1] > im.size[0]  # ruotata di 90 gradi: diventa verticale
    data = json.dumps({"name": "estate.json", "data": {"title": "Nuovo", "entries": []}}).encode()
    req = urllib.request.Request(base + "/api/manifest", data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        assert json.loads(r.read())["ok"]
    assert (wd / "estate.json.bak").exists()
    assert json.loads((wd / "estate.json").read_text())["title"] == "Nuovo"


def test_crop_rect_normalize_and_apply():
    assert mv.normalize_crop_rect(None) is None
    assert mv.normalize_crop_rect([0, 0, 1, 1]) is None  # tutta la foto = nessun ritaglio
    assert mv.normalize_crop_rect("0.1,0.2,0.5,0.4") == [0.1, 0.2, 0.5, 0.4]
    assert mv.normalize_crop_rect("x,y") is None and mv.normalize_crop_rect("0") is None
    r = mv.normalize_crop_rect([0.8, -1, 0.9, 2])
    assert r[0] + r[2] <= 1.0 + 1e-9 and r[1] == 0.0 and r[3] <= 1.0
    img = np.zeros((400, 600, 3), np.uint8)
    out, fc, fb = mv.apply_photo_edits_and_enhance(img, {"crop_rect": [0.25, 0.25, 0.5, 0.5], "adj_auto": False}, [0.5, 0.5],
                                                   [0.4, 0.4, 0.2, 0.2], is_v1=True)
    assert out.shape[:2] == (200, 300)
    assert fc == pytest.approx([0.5, 0.5]) and fb == pytest.approx([0.3, 0.3, 0.4, 0.4])
    out2, fc2, _ = mv.apply_photo_edits_and_enhance(img, {"crop_rect": [0.0, 0.0, 0.3, 0.3], "adj_auto": False}, [0.9, 0.9],
                                                    None, is_v1=True)
    assert out2.shape[:2] == (120, 180) and fc2 is None  # volto fuori dal ritaglio
    out3, _, _ = mv.apply_photo_edits_and_enhance(img, {"crop_rect": [0.25, 0.25, 0.5, 0.5], "adj_auto": False}, None, None,
                                                  is_v1=True, crop=False)
    assert out3.shape[:2] == (400, 600)
    e = mv.TimelineEntry.from_dict({"path": "/x.jpg", "crop_rect": [0, 0, 1, 1]})
    assert e.crop_rect is None
    e = mv.TimelineEntry.from_dict({"path": "/x.jpg", "crop_rect": [0.1, 0.1, 0.5, 0.5]})
    assert e.to_dict()["crop_rect"] == [0.1, 0.1, 0.5, 0.5]


def test_web_thumb_crop_and_nocrop(server):
    base, _, media = server
    from PIL import Image
    import io
    p = urllib.request.quote(str(media / "foto.jpg"))
    full = Image.open(io.BytesIO(_get(base + f"/api/thumb?path={p}&size=400&adj_auto=false")[2]))
    st, _, body = _get(base + f"/api/thumb?path={p}&size=400&adj_auto=false&crop_rect=0,0,0.5,1")
    crop = Image.open(io.BytesIO(body))
    assert st == 200 and abs(crop.size[0] - full.size[0] / 2) <= 2 and crop.size[1] == full.size[1]
    nocrop = Image.open(io.BytesIO(_get(base + f"/api/thumb?path={p}&size=400&adj_auto=false&crop_rect=0,0,0.5,1&nocrop=1")[2]))
    assert nocrop.size == full.size


def test_web_index_has_include_button_and_crop(server):
    base, _, _ = server
    html = _get(base + "/")[2].decode()
    for s in ('id="lb-inc"', 'id="lb-incside"', "✂ Ritaglia", 'id="crop-ok"', "Rimuovi ritaglio", "nocrop=1", "crop_rect"):
        assert s in html, s


# -----------------------------------------------------------------------------
#  7. End-to-end offline: analisi -> manifest -> anteprima MP4 con capitoli
# -----------------------------------------------------------------------------
def test_end_to_end_offline_preview(tmp_path):
    from PIL import Image
    media, music = tmp_path / "media", tmp_path / "music"
    media.mkdir()
    music.mkdir()
    for i in range(4):
        img = _horizon(3.0 if i == 1 else 0.0, 640, 427)
        ex = Image.Exif()
        when = dt.datetime(2026, 7, 28, 10, 0) + dt.timedelta(hours=i * 6)
        ex[306] = when.strftime("%Y:%m:%d %H:%M:%S")
        gps = ex.get_ifd(0x8825)
        lat, lon = (41.9 + i * 0.001, 12.49) if i < 2 else (43.77 + i * 0.001, 11.25)
        gps[1], gps[2], gps[3], gps[4] = "N", (float(int(lat)), float(int((lat % 1) * 60)), 0.0), "E", (float(int(lon)), float(int((lon % 1) * 60)), 0.0)
        Image.fromarray(img).save(media / f"foto_{i}.jpg", exif=ex)
    r = mv.run_ffmpeg(["-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=15:d=3", "-f", "lavfi", "-i",
                       "sine=f=330:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-metadata",
                       "creation_time=2026-07-28T13:00:00Z", str(media / "clip.mp4")], timeout=120)
    assert r.returncode == 0
    wav = tmp_path / "m.wav"
    mv.write_wav(wav, np.stack([_synth(lead=0.5, body=20, tail=0.5)] * 2, axis=1))
    assert mv.run_ffmpeg(["-loglevel", "error", "-y", "-i", str(wav), "-c:a", "libmp3lame", str(music / "brano.mp3")], timeout=60).returncode == 0
    manifest = tmp_path / "progetto.json"
    out = tmp_path / "out" / "video.mp4"
    common = ["--offline", "--map-min-items", "1", "--map-min-km", "10"]
    rc = mv.main(["--media-dir", str(media), "--music-dir", str(music), "-o", str(out), "--title", "Test", "--dry-run",
                  "--export-manifest", str(manifest)] + common)
    assert rc == 0 and manifest.exists()
    data = json.loads(manifest.read_text())
    assert data["media_dir"] == str(media.resolve())
    kinds = [e["kind"] for e in data["entries"]]
    assert kinds.count("photo") == 4 and kinds.count("video") == 1 and "map" in kinds
    assert any(abs(e["straighten_deg"] - 3.0) < 0.7 for e in data["entries"] if e["kind"] == "photo")
    rc = mv.main(["--from-manifest", str(manifest), "--preview", "-o", str(out)] + common)
    assert rc == 0 and out.exists() and out.stat().st_size > 10000
    probe = mv.run_ffmpeg(["-i", str(out)], timeout=30).stderr.decode("utf-8", "replace")
    assert "1280x720" in probe and "Chapter" in probe and "Audio: aac" in probe
    assert (tmp_path / "out" / "video_capitoli.txt").read_text().startswith("00:00 Introduzione")


# -----------------------------------------------------------------------------
#  8. LocalItalianGeoDB su un mini-DB GeoNames locale (nessuna rete)
# -----------------------------------------------------------------------------
def test_geodb_lookup_with_local_db(tmp_path):
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "geonames_it.sqlite"))
    db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
    db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)", [
        (1, "Simon's Town", None, -34.1925, 18.4355, "PPL", "ZA", "11", 6500),
        (2, "Boulders Hamlet", None, -34.1990, 18.4470, "PPL", "ZA", "11", 50),
        (3, "Firenze", "Firenze", 43.7696, 11.2558, "PPLA", "IT", "16", 380000),
        (4, "Florence Suburb", None, 43.7750, 11.2600, "PPL", "IT", "16", 900),
        (5, "Cape Town", "Città del Capo", -33.9258, 18.4232, "PPLA", "ZA", "11", 3400000),
    ])
    db.commit()
    db.close()
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=True)
    poi = sqlite3.connect(str(geo.poi_cache_path))
    poi.execute("INSERT INTO gn_poi VALUES (10, 'ZA', 'Spiaggia di Boulders', -34.1972, 18.4515, 'BCH')")
    poi.execute("INSERT INTO gn_done VALUES ('ZA')")
    poi.commit()
    poi.close()
    r = geo.lookup(-34.1970, 18.4510)
    assert r["city_name"] == "Simon's Town" and r["country"] == "Sudafrica"
    assert r["location_name"] == "Spiaggia di Boulders • Simon's Town, Sudafrica"
    r2 = geo.lookup(43.7740, 11.2595)  # piu' vicina a "Florence Suburb", ma Firenze (entro 2 km) e' piu' popolosa
    assert r2["city_name"] == "Firenze" and r2["location_name"] == "Firenze, Italia"
    assert geo.country_it("FR") == "Francia"
    assert mv.translate_marine_name("Gulf of Lion") == "Golfo del Leone"
    assert mv.translate_marine_name("Mediterranean Sea") == "Mar Mediterraneo"
    ring = np.array([[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], float)
    assert mv.point_in_polygon(5, 5, ring) and not mv.point_in_polygon(15, 5, ring)


def test_place_detail_levels():
    e = mv.TimelineEntry(kind="photo", location_name="Villa Ada • Parioli, Roma, Italia", city_name="Roma",
                         country="Italia", district="Parioli")
    assert mv.place_label(e, "localita") == "Villa Ada • Parioli, Roma, Italia"
    assert mv.place_label(e, "quartiere") == "Parioli, Roma, Italia"
    assert mv.place_label(e, "citta") == "Roma, Italia"
    assert mv.place_label(e, "paese") == "Italia"
    e.user_edits = ["location_name"]  # etichetta scritta a mano: invariata
    assert mv.place_label(e, "paese") == "Villa Ada • Parioli, Roma, Italia"
    sea = mv.TimelineEntry(location_name="In navigazione • Mar Rosso", city_name="Mar Rosso", country="Egitto")
    assert mv.place_label(sea, "citta") == "In navigazione • Mar Rosso"
    p = mv.build_parser()
    args = p.parse_args(["--media-dir", ".", "--place-detail", "citta"])
    assert mv.options_from_args(args)["place_detail"] == "citta"


def _photo_seg(tmp_path, w, h, idx=0, face=None):
    rng = np.random.default_rng(1)
    img = (rng.random((h, w, 3)) * 120 + 40).astype(np.uint8)  # niente bianco nell'immagine
    p = tmp_path / f"p_{w}x{h}.png"
    cv2.imwrite(str(p), img)
    e = mv.TimelineEntry(id=p.name, kind="photo", path=str(p), prefix=mv.file_prefix(p.name), timestamp_source="exif")
    e.duration = 4.0
    if face:
        e.face_center, e.face_box = face
    seg = mv.PhotoSegment(e, 640, 360, idx, {"vertical_bg": "blur", "straighten": False}, mv.OverlayCache(640, 360), None)
    seg.prepare()
    return seg


@pytest.mark.parametrize("w,h", [(800, 600), (900, 600), (600, 600), (960, 540)])
def test_landscape_photos_fill_16_9_frame(tmp_path, w, h):
    seg = _photo_seg(tmp_path, w, h)
    assert not seg.vertical_mode
    for t in (0.0, 2.0, 4.0):
        fr = seg.frame(t)
        assert fr.shape == (360, 640, 3)
        top = fr[: int(360 * 0.8)]  # sopra la fascia luogo/data
        assert (top.min(axis=2) >= 200).sum() == 0  # nessun bordo bianco / chiaro
        assert top[:, :4].mean() > 25 and top[:, -4:].mean() > 25  # niente bande scure laterali


def test_portrait_photo_stays_whole_without_white_border(tmp_path):
    seg = _photo_seg(tmp_path, 600, 900)
    assert seg.vertical_mode
    fr = seg.frame(0.0)
    assert (fr[: int(360 * 0.8)].min(axis=2) >= 200).sum() == 0


def test_landscape_crop_keeps_faces_in_frame(tmp_path):
    # 4:3 con volti in alto: il ritaglio 16:9 iniziale deve contenere le teste
    seg = _photo_seg(tmp_path, 800, 600, face=([0.5, 0.18], [0.4, 0.08, 0.2, 0.2]))
    (c0, w0), _ = seg.kb
    ih = seg.src.shape[0]
    vh = w0 * 360 / 640
    top = c0[1] - vh / 2
    assert top <= (0.08 - 0.2 * 0.35) * ih + 1


# -----------------------------------------------------------------------------
#  Correzione data/ora (fotocamera con orologio sbagliato), non distruttiva
# -----------------------------------------------------------------------------
def test_parse_time_offset():
    for v, exp in (("+1h", 3600), ("-2h30m", -9000), ("+0:42", 2520), ("-0:05:30", -330), ("1d", 86400),
                   ("90m", 5400), ("45s", 45), (3600, 3600), ("", 0), (None, 0), ("1.5h", 5400)):
        assert mv.parse_time_offset(v) == exp, v


def test_resolve_photo_timestamp_at_sea_keeps_exif_with_offset():
    # foto in navigazione (crociera 2026): il fuso delle coordinate e' nautico (UTC+0/+1), l'ora della nave +02:00
    if mv.timezone_at(41.79, 4.66) is None:
        pytest.skip("timezonefinder non disponibile")
    p = Path("x.jpg")
    meta = {"exif_dt": dt.datetime(2026, 7, 27, 21, 40, 3), "offset": "+02:00",
            "gps_utc": dt.datetime(2026, 7, 27, 19, 40, 2), "lat": 41.7877728, "lon": 4.6614736}
    assert mv.resolve_photo_timestamp(meta, p) == (dt.datetime(2026, 7, 27, 21, 40, 3), "exif")
    # stesso caso senza offset EXIF: resta la vecchia regola (ora GPS nel fuso delle coordinate)
    ts, src = mv.resolve_photo_timestamp(dict(meta, offset=None), p)
    assert src == "gps" and ts != meta["exif_dt"]
    # orologio della fotocamera davvero sbagliato (EXIF-offset non coincide col GPS): vince il GPS
    wrong = dict(meta, exif_dt=dt.datetime(2026, 7, 27, 23, 10, 0))
    assert mv.resolve_photo_timestamp(wrong, p)[1] == "gps"
    assert mv.parse_utc_offset("+02:00") == dt.timedelta(hours=2)
    assert mv.parse_utc_offset("-0530") == -dt.timedelta(hours=5, minutes=30)
    assert mv.parse_utc_offset("") is None and mv.parse_utc_offset(None) is None


def test_apply_time_corrections_offset_manual_and_resort():
    t0 = dt.datetime(2026, 8, 1, 10, 0)
    a = _src("a.jpg", t0, None, None, "f", "Apple iPhone 15")
    b = _src("b.jpg", t0 - dt.timedelta(minutes=30), None, None, "f", "Canon EOS 200D")  # orologio 1h indietro
    c = _src("c.jpg", t0 + dt.timedelta(hours=1), None, None, "f", "Apple iPhone 15")
    d = _src("d.jpg", t0 + dt.timedelta(hours=2), None, None, "f", "")
    d.timestamp_manual = "2026-08-01T08:00:00"
    m = mv.TimelineEntry(id="map_x", kind="map", timestamp=c.timestamp)
    ents = [b, a, m, c, d]
    n = mv.apply_time_corrections(ents, {"Canon EOS 200D": "+1h"})
    assert n == 2
    assert b.timestamp == "2026-08-01T10:30:00" and b.timestamp_orig == "2026-08-01T09:30:00"
    assert d.timestamp == "2026-08-01T08:00:00" and d.timestamp_orig == "2026-08-01T12:00:00"
    assert mv.apply_time_corrections(ents, {"Canon EOS 200D": 3600}) == 0  # idempotente
    out = mv.sort_timeline(ents)
    assert [e.id for e in out] == ["fd.jpg", "fa.jpg", "fb.jpg", "map_x", "fc.jpg"]  # la mappa resta prima di c
    mv.apply_time_corrections(ents, {})  # tolta la correzione: torna l'orario originale
    assert b.timestamp == "2026-08-01T09:30:00"


def test_manual_time_is_not_overridden_by_twin_fix():
    t0 = dt.datetime(2026, 7, 10, 10, 0)
    ph = _e("IMG_0002.HEIC", t0, 41.9, 12.5)
    vd = _e("IMG_0002.MOV", t0 + dt.timedelta(hours=5), None, None, kind="video")
    vd.timestamp_source = "creation_time"
    vd.timestamp_manual = vd.timestamp
    mv.validate_and_fix_spatiotemporal_coherency([ph, vd], fix=True)
    assert vd.dt == t0 + dt.timedelta(hours=5)


def test_time_corrections_survive_reanalysis_and_render_order(tmp_path):
    from PIL import Image
    media = tmp_path / "media"
    media.mkdir()
    t0 = dt.datetime(2026, 7, 28, 10, 0)
    specs = [("p1.jpg", "Apple", "iPhone 15", t0), ("p2.jpg", "Apple", "iPhone 15", t0 + dt.timedelta(hours=2)),
             ("c1.jpg", "Canon", "EOS 200D", t0 + dt.timedelta(hours=3)),  # in realta' scattata alle 11 (orologio +2h)
             ("c2.jpg", "Canon", "EOS 200D", t0 + dt.timedelta(hours=5))]
    for name, make, model, when in specs:
        ex = Image.Exif()
        ex[271], ex[272], ex[306] = make, model, when.strftime("%Y:%m:%d %H:%M:%S")
        Image.fromarray(_horizon(0.0, 320, 214)).save(media / name, exif=ex)
    manifest = tmp_path / "p.json"
    base = ["--media-dir", str(media), "-o", str(tmp_path / "v.mp4"), "--dry-run", "--export-manifest", str(manifest),
            "--offline", "--no-map"]
    assert mv.main(base) == 0
    data = json.loads(manifest.read_text())
    names = lambda d: [Path(e["path"]).name for e in d["entries"]]  # noqa: E731
    assert names(data) == ["p1.jpg", "p2.jpg", "c1.jpg", "c2.jpg"]
    canon = next(e["device"] for e in data["entries"] if e["path"].endswith("c1.jpg"))
    assert canon
    # l'utente (web app) corregge la fotocamera di -2h e fissa a mano p2 alle 09:00
    data["time_offsets"] = {canon: -7200}
    for e in data["entries"]:
        if e["path"].endswith("p2.jpg"):
            e["timestamp_manual"] = "2026-07-28T09:00:00"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert mv.main(base) == 0  # ri-analisi: le correzioni restano e l'ordine segue gli orari corretti
    data = json.loads(manifest.read_text())
    assert names(data) == ["p2.jpg", "p1.jpg", "c1.jpg", "c2.jpg"]
    assert data["time_offsets"] == {canon: -7200.0}
    c1 = next(e for e in data["entries"] if e["path"].endswith("c1.jpg"))
    assert c1["timestamp"] == "2026-07-28T11:00:00" and c1["timestamp_orig"] == "2026-07-28T13:00:00"
    # da riga di comando: --time-offset sostituisce la correzione salvata
    assert mv.main(base + ["--time-offset", f"{canon}=-4h"]) == 0
    data = json.loads(manifest.read_text())
    assert names(data) == ["c1.jpg", "p2.jpg", "p1.jpg", "c2.jpg"] and data["time_offsets"] == {canon: -14400.0}
    # render da manifest: la correzione d'orario salvata viene applicata e la timeline riordinata
    data["time_offsets"] = {}
    manifest.write_text(json.dumps(data), encoding="utf-8")
    loaded = mv.load_manifest(manifest)
    assert mv.apply_time_corrections(loaded["entries"], loaded.get("time_offsets")) == 2
    assert [Path(e.path).name for e in mv.sort_timeline(loaded["entries"])] == ["p2.jpg", "p1.jpg", "c1.jpg", "c2.jpg"]


def test_web_index_has_time_editor(server):
    base, _, _ = server
    html = _get(base + "/")[2].decode()
    for s in ("🕒 Orari fotocamere", "Tutta la fotocamera", "Solo questo file", "⇠ Sposta prima", "Sposta dopo ⇢",
              "Orario corretto", 'type="datetime-local"'):
        assert s in html, s


# -----------------------------------------------------------------------------
#  Scelta di progetto e cartella progetti dalla web app
# -----------------------------------------------------------------------------
def _post(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _project(path, title, media):
    path.write_text(json.dumps({"app": "MontaggioVacanze", "title": title, "media_dir": str(media), "entries": []}),
                    encoding="utf-8")


def test_web_index_has_project_chooser(server):
    base, _, _ = server
    html = _get(base + "/")[2].decode()
    for s in ("📂 Progetti", "📂 Scegli il progetto", "📁 Cambia cartella…", "📄 Apri un file .json…", "Cartella progetto",
              "— scegli progetto —"):
        assert s in html, s


def test_web_change_workdir_and_open_project_file(server, tmp_path):
    base, wd, media = server
    other = tmp_path / "altri_progetti"
    other.mkdir()
    _project(other / "inverno.json", "Inverno", media)
    (other / "dati.json").write_text("{}", encoding="utf-8")
    try:
        # cartella inesistente -> errore, la cartella attuale non cambia
        st, j = _post(base + "/api/workdir", {"path": str(tmp_path / "non_esiste")})
        assert st == 400 and not j["ok"]
        st, j = _post(base + "/api/workdir", {"path": str(other)})
        assert st == 200 and j["workdir"] == str(other.resolve())
        j = json.loads(_get(base + "/api/manifests")[2])
        assert [m["name"] for m in j["manifests"]] == ["inverno.json"] and j["workdir"] == str(other.resolve())
        # il browser mostra solo i .json che sono progetti
        j = json.loads(_get(base + "/api/browse?kind=project&path=" + urllib.request.quote(str(other)))[2])
        assert [f["name"] for f in j["files"] if f.get("project")] == ["inverno.json"]
        # aprire un .json di un'altra cartella sposta li' la cartella progetti
        st, j = _post(base + "/api/open-project", {"path": str(wd / "estate.json")})
        assert st == 200 and j["name"] == "estate.json" and j["workdir"] == str(wd.resolve())
        st, j = _post(base + "/api/open-project", {"path": str(other / "dati.json")})
        assert st == 400
        # nuova cartella creata su richiesta
        st, j = _post(base + "/api/workdir", {"path": str(tmp_path / "nuova" / "sotto"), "create": True})
        assert st == 200 and (tmp_path / "nuova" / "sotto").is_dir()
        assert json.loads(_get(base + "/api/manifests")[2])["manifests"] == []
    finally:
        _post(base + "/api/workdir", {"path": str(wd)})


def test_workdir_is_remembered_between_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("MONTAGGIO_STUDIO_SETTINGS", str(tmp_path / "cfg" / "studio.json"))
    start, chosen = tmp_path / "start", tmp_path / "scelta"
    start.mkdir()
    chosen.mkdir()
    srv = web.make_server("127.0.0.1", 0, start, remember=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        st, j = _post(base + "/api/workdir", {"path": str(chosen)})
        assert st == 200
        assert json.loads(_get(base + "/api/workdir")[2])["recent"][:2] == [str(chosen.resolve()), str(start.resolve())]
    finally:
        srv.shutdown()
        srv.server_close()
    srv2 = web.make_server("127.0.0.1", 0, start, remember=True)
    try:
        assert srv2.RequestHandlerClass.workdir == chosen.resolve()  # type: ignore[attr-defined]
        assert srv2.RequestHandlerClass.jobs.workdir == chosen.resolve()  # type: ignore[attr-defined]
    finally:
        srv2.server_close()
    # senza remember (o se la cartella salvata sparisce) si usa --workdir
    srv3 = web.make_server("127.0.0.1", 0, start)
    try:
        assert srv3.RequestHandlerClass.workdir == start.resolve()  # type: ignore[attr-defined]
    finally:
        srv3.server_close()


# -----------------------------------------------------------------------------
#  Cartella media: sottocartelle e foto RAW
# -----------------------------------------------------------------------------
def _media_tree(root):
    from PIL import Image
    (root / "giorno2" / "spiaggia").mkdir(parents=True)
    img = Image.fromarray(_marker_image())
    img.save(root / "a.jpg")
    img.save(root / "giorno2" / "b.jpg")
    img.save(root / "giorno2" / "spiaggia" / "c.jpg")
    (root / "giorno2" / "b.CR2").write_bytes(b"raw")        # RAW con JPEG gemello -> sempre saltato
    (root / "giorno2" / "solo_raw.nef").write_bytes(b"raw")  # RAW senza JPEG
    (root / ".nascosta").mkdir()
    img.save(root / ".nascosta" / "x.jpg")


def test_scan_media_dir_recursive_and_raw(tmp_path, monkeypatch):
    _media_tree(tmp_path)
    names = lambda ps: sorted(p.name for p in ps)  # noqa: E731
    photos, videos = mv.scan_media_dir(tmp_path)
    assert names(photos) == ["a.jpg", "b.jpg", "c.jpg"] and videos == []
    photos, _ = mv.scan_media_dir(tmp_path, recursive=False)
    assert names(photos) == ["a.jpg"]
    monkeypatch.setattr(mv, "RAW_OK", True)
    photos, _ = mv.scan_media_dir(tmp_path, include_raw=True)
    assert names(photos) == ["a.jpg", "b.jpg", "c.jpg", "solo_raw.nef"]
    monkeypatch.setattr(mv, "RAW_OK", False)  # senza rawpy i RAW vengono ignorati senza errori
    assert names(mv.scan_media_dir(tmp_path, include_raw=True)[0]) == ["a.jpg", "b.jpg", "c.jpg"]


def test_media_options_cli_and_manifest_roundtrip():
    assert web.cli_flags_from_options({"recursive": True, "include_raw": False}) == []
    f = web.cli_flags_from_options({"recursive": False, "include_raw": True})
    assert "--no-recursive" in f and "--include-raw" in f
    parser = mv.build_parser()
    args = parser.parse_args(["--media-dir", ".", "--no-recursive", "--include-raw"])
    opts = mv.options_from_args(args)
    assert opts["recursive"] is False and opts["include_raw"] is True
    args2 = parser.parse_args(["--media-dir", "."])
    mv.apply_options_to_args(args2, opts, parser)
    assert args2.no_recursive is True and args2.include_raw is True


def test_quick_counts_split_here_subfolders_raw(tmp_path):
    _media_tree(tmp_path)
    c = web.quick_counts(tmp_path)
    assert (c["media_here"], c["media_sub"], c["raw_here"], c["raw_sub"], c["subdirs"]) == (1, 2, 0, 2, 1)
    assert c["media"] == 3


def test_raw_photo_loading_uses_embedded_preview_and_flip(tmp_path, monkeypatch):
    from PIL import Image
    import io as _io
    import types
    buf = _io.BytesIO()
    Image.new("RGB", (2000, 1000), (200, 30, 30)).save(buf, "JPEG")

    class FakeRaw:
        sizes = types.SimpleNamespace(flip=6, width=2000, height=1000)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_thumb(self):
            return types.SimpleNamespace(format="jpeg", data=buf.getvalue())

        def postprocess(self, **kw):  # pragma: no cover - non deve servire
            raise AssertionError("doveva usare l'anteprima incorporata")

    fake = types.SimpleNamespace(imread=lambda p: FakeRaw(), ThumbFormat=types.SimpleNamespace(JPEG="jpeg"))
    monkeypatch.setattr(mv, "rawpy", fake)
    monkeypatch.setattr(mv, "RAW_OK", True)
    p = tmp_path / "scatto.ARW"
    p.write_bytes(b"raw")
    img = mv.load_image_rgb(p, max_side=800)
    assert img.shape[:2] == (800, 400)  # verticale (flip 6) e ridotta
    assert img[400, 200, 0] > 150 and img[400, 200, 1] < 80
    meta = mv.extract_photo_metadata(p)
    assert (meta["width"], meta["height"]) == (1000, 2000)


@pytest.mark.skipif(mv.exifread is None, reason="exifread non installato")
def test_raw_exif_metadata_with_exifread(tmp_path, monkeypatch):
    from PIL import Image
    monkeypatch.setattr(mv, "RAW_OK", False)
    im = Image.new("RGB", (64, 48), (10, 10, 10))
    ex = Image.Exif()
    ex[271], ex[272], ex[306] = "NIKON CORPORATION", "NIKON D750", "2025:08:14 10:11:12"
    p = tmp_path / "x.tif"
    im.save(p, exif=ex)
    raw = tmp_path / "DSC_0001.NEF"  # i NEF sono TIFF: exifread li legge allo stesso modo
    raw.write_bytes(p.read_bytes())
    meta = mv.extract_photo_metadata(raw)
    assert meta["exif_dt"] == dt.datetime(2025, 8, 14, 10, 11, 12)
    assert "D750" in meta["device"]


def test_web_index_has_media_folder_options(server):
    base, _, _ = server
    html = _get(base + "/")[2].decode()
    for s in ('id="b-rec"', 'id="b-noraw"', 'id="n-rec"', 'id="f-noraw"', "Includi sottocartelle", "Escludi RAW"):
        assert s in html, s


def test_place_names_in_latin_script(tmp_path):
    import sqlite3
    assert mv._is_latin("Città di Castello") and mv._is_latin("Łódź") and not mv._is_latin("አዲስ አበባ")
    assert not mv._is_latin("Αθήνα") and not mv._is_latin("東京")
    # Nominatim senza nome italiano: i campi in amarico vengono scartati, il POI usa name:en
    amh = {"category": "tourism", "type": "museum", "name": "ብሔራዊ ሙዚየም",
           "namedetails": {"name": "ብሔራዊ ሙዚየም", "name:en": "National Museum of Ethiopia"},
           "address": {"suburb": "አራዳ", "city": "አዲስ አበባ", "country": "ኢትዮጵያ", "country_code": "et"}}
    r = mv.parse_nominatim_reverse(amh)
    assert r["city"] == "" and r["district"] == "" and r["country"] == "" and r["cc"] == "ET"
    assert r["poi"] == "National Museum of Ethiopia"
    db = sqlite3.connect(str(tmp_path / "geonames_it.sqlite"))
    db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
    db.execute("INSERT INTO places VALUES (1, 'Addis Ababa', 'Addis Abeba', 9.025, 38.7469, 'PPLC', 'ET', '44', 2757729)")
    db.commit()
    db.close()
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=True)
    cache = sqlite3.connect(str(geo.poi_cache_path))
    # vecchia risposta in cache con il nome in amarico: offline si ricade sul nome italiano GeoNames
    cache.execute("INSERT INTO osm_rev VALUES (?,?,?)", (geo._rev_cell(9.03, 38.75), json.dumps(
        {"poi": "", "district": "አራዳ", "subdivision": "", "city": "አዲስ አበባ", "country": "ኢትዮጵያ", "cc": "ET"}), "x"))
    # risposta in inglese (accept-language it,en): il nome inglese diventa quello italiano GeoNames
    cache.execute("INSERT INTO osm_rev VALUES (?,?,?)", (geo._rev_cell(9.01, 38.76), json.dumps(
        {"poi": "", "district": "Bole", "subdivision": "", "city": "Addis Ababa", "country": "Ethiopia", "cc": "ET"}), "x"))
    cache.commit()
    cache.close()
    r = geo.lookup(9.03, 38.75)
    assert r["city_name"] == "Addis Abeba" and r["location_name"] == "Addis Abeba, Etiopia", r
    r = geo.lookup(9.01, 38.76)
    assert r["location_name"] == "Bole, Addis Abeba, Etiopia", r


def test_italian_names_from_osm_and_wikidata(tmp_path, monkeypatch):
    import sqlite3
    import urllib.parse as up
    assert mv._same_name("Kraków", "Krakow") and mv._fold_name("Saint-Denis") == "saint denis"
    db = sqlite3.connect(str(tmp_path / "geonames_it.sqlite"))
    db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
    db.execute("INSERT INTO places VALUES (1, 'Gondar', NULL, 12.6, 37.4667, 'PPLA2', 'ET', '46', 153914)")
    db.commit()
    db.close()
    calls = []

    def fake_get(url, timeout=30.0, headers=None):
        calls.append(url)
        q = dict(up.parse_qsl(up.urlparse(url).query))
        if "wikidata" in url:
            labels = {"Q1": {"value": "Castello di Fasilide"}, "Q2": {"value": "Gondar"}}
            return json.dumps({"entities": {q["ids"]: {"labels": {"it": labels[q["ids"]]}}}}).encode()
        if q["zoom"] == "18":
            return json.dumps({"category": "historic", "type": "castle", "name": "Fasil Ghebbi",
                               "namedetails": {"name": "ፋሲል ግቢ", "name:en": "Fasil Ghebbi"}, "extratags": {"wikidata": "Q1"},
                               "boundingbox": ["12.60", "12.61", "37.46", "37.47"],
                               "address": {"city": "Gonder", "country": "Ethiopia", "country_code": "et"}}).encode()
        return json.dumps({"name": "Gonder", "namedetails": {"name": "ጎንደር", "name:en": "Gonder"},
                           "extratags": {"wikidata": "Q2"}}).encode()

    monkeypatch.setattr(mv, "http_get", fake_get)
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=False, auto_download=False)
    geo._last_osm = -10.0
    monkeypatch.setattr(mv.time, "sleep", lambda s: None)
    r = geo.lookup(12.605, 37.465, accuracy_m=10)
    assert r["city_name"] == "Gondar" and r["location_name"] == "Castello di Fasilide • Gondar, Etiopia", r
    n = len(calls)
    # seconda volta: tutto dalla cache permanente, nessuna richiesta
    geo2 = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=False, auto_download=False)
    assert geo2.lookup(12.605, 37.465, accuracy_m=10)["location_name"] == r["location_name"] and len(calls) == n


def test_overlay_place_uses_same_font_as_date(monkeypatch):
    drawn = []
    real = mv.ImageDraw.ImageDraw.text

    def spy(self, xy, text, *a, **k):
        drawn.append((text, k["font"].getname(), k["font"].size, k["fill"], xy[1]))
        return real(self, xy, text, *a, **k)

    monkeypatch.setattr(mv.ImageDraw.ImageDraw, "text", spy)
    place, when = "Trastevere, Roma, Italia", "23/12/2026  09:30"
    mv.OverlayCache(1920, 1080).get(place, when)
    style = {t: [d[1:] for d in drawn if d[0] == t] for t in (place, when)}
    assert len(style[place]) == 2 and style[place] == style[when]


def test_poi_names_italian_not_english(tmp_path, monkeypatch):
    import sqlite3
    import urllib.parse as up
    db = sqlite3.connect(str(tmp_path / "geonames_it.sqlite"))
    db.execute("CREATE TABLE places (id INTEGER PRIMARY KEY, name TEXT, name_it TEXT, lat REAL, lon REAL, fcode TEXT, cc TEXT, admin1 TEXT, pop INTEGER)")
    db.execute("INSERT INTO places VALUES (1, 'Savona', 'Savona', 44.3079, 8.4810, 'PPLA2', 'IT', '08', 60000)")
    db.commit()
    db.close()
    calls = []

    def fake_get(url, timeout=30.0, headers=None):
        q = dict(up.parse_qsl(up.urlparse(url).query))
        calls.append(q)
        if "wikidata" in url:
            if q.get("list") == "search":
                assert q["srsearch"] == "haswbstatement:P1566=777"
                return json.dumps({"query": {"search": [{"title": "Q9"}]}}).encode()
            return json.dumps({"entities": {q["ids"]: {"labels": {"it": {"value": "Torre del Brandale"}}}}}).encode()
        if float(q["lat"]) > 44.305:  # Priamar: niente name:it, nome locale italiano, name:en inglese
            return json.dumps({"category": "historic", "type": "castle",
                               "name": "Fortezza del Priamar" if q["accept-language"] == "it" else "Priamar Fortress",
                               "namedetails": {"name": "Fortezza del Priamar", "name:en": "Priamar Fortress"},
                               "boundingbox": ["44.300", "44.310", "8.470", "8.490"],
                               "address": {"city": "Savona", "country": "Italia", "country_code": "it"}}).encode()
        return json.dumps({"category": "highway", "type": "residential", "name": "Via Pia",
                           "address": {"road": "Via Pia", "city": "Savona", "country": "Italia", "country_code": "it"}}).encode()

    monkeypatch.setattr(mv, "http_get", fake_get)
    monkeypatch.setattr(mv.time, "sleep", lambda s: None)
    geo = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=False, auto_download=False)
    # risposta salvata da una versione precedente con il nome inglese: viene richiesta di nuovo
    cache = sqlite3.connect(str(geo.poi_cache_path))
    cache.execute("INSERT INTO osm_rev VALUES (?,?,?)", (geo._rev_cell(44.3065, 8.4790), json.dumps(
        {"poi": "Priamar Fortress", "poi_wd": "", "district": "", "subdivision": "", "city": "Savona",
         "country": "Italia", "cc": "IT"}), "x"))
    # POI GeoNames con nome inglese: etichetta italiana via Wikidata (P1566 = id GeoNames)
    cache.execute("INSERT INTO gn_poi VALUES (777, 'IT', 'Brandale Tower', 44.3085, 8.4820, 'TOWR')")
    cache.execute("INSERT INTO gn_done VALUES ('IT')")
    cache.commit()
    cache.close()
    r = geo.lookup(44.3065, 8.4790, accuracy_m=10)
    assert r["location_name"] == "Fortezza del Priamar • Savona, Italia", r
    assert calls[0]["accept-language"] == "it"  # in Italia basta la richiesta in italiano
    r = geo.lookup(44.3040, 8.4820, accuracy_m=10)
    assert r["location_name"] == "Torre del Brandale • Savona, Italia", r
    n = len(calls)
    geo2 = mv.LocalItalianGeoDB(cache_dir=tmp_path, offline=False, auto_download=False)
    assert geo2.lookup(44.3065, 8.4790, accuracy_m=10)["location_name"] == "Fortezza del Priamar • Savona, Italia"
    assert geo2.lookup(44.3040, 8.4820, accuracy_m=10)["location_name"] == "Torre del Brandale • Savona, Italia"
    assert len(calls) == n  # tutto dalla cache permanente
