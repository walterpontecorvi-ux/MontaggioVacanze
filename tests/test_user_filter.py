"""Filtro media di inclusione/esclusione (periodo, giorni, fasce orarie, fotocamere, tipo, cartelle) (v5.7)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("MONTAGGIO_CACHE_DIR", tempfile.mkdtemp(prefix="mv_test_cache_"))  # nessun download reale
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import montaggio_vacanze as mv  # noqa: E402
import manifest_editor_web as web  # noqa: E402


def _m(name, ts, kind="photo", device="", rel=None):
    return mv.TimelineEntry(id=name, kind=kind, path=f"/x/{name}", rel_path=rel or name, timestamp=ts, device=device)


def test_filter_reasons_period_days_ranges_devices_kinds_folders():
    f = {"date_from": "2026-07-28", "date_to": "2026-07-30T18:00", "exclude_days": ["2026-07-29"],
         "exclude_ranges": [{"from": "2026-07-30T12:00", "to": "2026-07-30T13:00"}]}
    r = lambda e, flt=f: mv.media_filter_reason(e, flt)  # noqa: E731
    assert r(_m("a", "2026-07-27T23:59:59")).startswith("prima del")
    assert r(_m("b", "2026-07-28T00:00:00")) == ""
    assert r(_m("c", "2026-07-29T10:00:00")).startswith("giorno 29/07")
    assert r(_m("d", "2026-07-30T12:30:00")).startswith("fascia esclusa")
    assert r(_m("e", "2026-07-30T13:00:30")).startswith("fascia esclusa")  # "fino alle 13:00" comprende tutto quel minuto
    assert r(_m("e2", "2026-07-30T13:01:00")) == ""
    assert r(_m("f", "2026-07-30T18:00:59")) == ""
    assert r(_m("g", "2026-07-30T18:01:00")).startswith("dopo il")
    assert r(_m("h", None)) == ""  # senza data passa, salvo exclude_undated
    assert r(_m("h", None), {**f, "exclude_undated": True}) == "senza data"
    assert r(_m("i", "2026-07-28T10:00", kind="video"), {"exclude_kinds": ["video"]}) == "tipo video"
    assert r(_m("j", "2026-07-28T10:00", device=""), {"exclude_devices": [mv.UNKNOWN_DEVICE]}).startswith("fotocamera")
    assert r(_m("k", "2026-07-28T10:00", rel="drone/k.jpg"), {"exclude_folders": ["drone"]}) == "cartella drone"
    assert r(_m("l", "2026-07-28T10:00", rel="l.jpg"), {"exclude_folders": [mv.ROOT_FOLDER]}) == "cartella " + mv.ROOT_FOLDER
    # disattivato, forzato dall'utente e mappe: passano sempre
    assert r(_m("c", "2026-07-29T10:00:00"), {**f, "enabled": False}) == ""
    forced = _m("c", "2026-07-29T10:00:00")
    forced.filter_override = True
    assert r(forced) == ""
    assert r(_m("map", "2026-07-29T10:00:00", kind="map")) == ""
    assert not mv.media_filter_active({}) and not mv.media_filter_active({"enabled": False, "date_from": "2026-01-01"})
    assert mv.media_filter_active({"exclude_days": ["2026-07-29"]})


def test_apply_filter_restore_and_orphan_maps():
    a, b, c = _m("a", "2026-07-28T10:00"), _m("b", "2026-07-29T10:00"), _m("c", "2026-07-30T10:00")
    m1 = mv.TimelineEntry(id="m1", kind="map", include=True)  # verso il 29
    m2 = mv.TimelineEntry(id="m2", kind="map", include=True, map_manual=True)
    m3 = mv.TimelineEntry(id="m3", kind="map", include=True)  # verso il 30
    ents = [a, m1, b, m2, c, m3]
    hit = mv.apply_media_filter(ents, {"exclude_days": ["2026-07-29"]})
    assert hit == [b] and not b.include and a.include and c.include
    assert mv.drop_orphan_auto_maps(ents) == 2  # m1 non ha piu' media dopo; m3 e' in fondo; m2 e' dell'utente
    assert not m1.include and m2.include and not m3.include
    mv.restore_media_filter(hit)
    assert b.include


def _photos(media, specs):
    from PIL import Image
    for name, make, when in specs:
        ex = Image.Exif()
        ex[271], ex[272], ex[306] = make, make + " X", when.strftime("%Y:%m:%d %H:%M:%S")
        Image.fromarray(np.full((214, 320, 3), 128, np.uint8)).save(media / name, exif=ex)


def test_filter_survives_reanalysis_and_is_applied_on_render(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    t0 = dt.datetime(2026, 7, 28, 10, 0)
    _photos(media, [("d1.jpg", "Apple", t0), ("d2.jpg", "Apple", t0 + dt.timedelta(days=1)),
                    ("d3.jpg", "Canon", t0 + dt.timedelta(days=2)), ("d3b.jpg", "Apple", t0 + dt.timedelta(days=2, hours=1))])
    manifest = tmp_path / "p.json"
    base = ["--media-dir", str(media), "-o", str(tmp_path / "v.mp4"), "--dry-run", "--export-manifest", str(manifest),
            "--offline", "--no-map", "--keep-duplicates"]
    assert mv.main(base + ["--date-from", "2026-07-29"]) == 0
    data = json.loads(manifest.read_text())
    assert data["media_filter"]["date_from"] == "2026-07-29" and data["media_filter"]["enabled"]
    # nel manifest i media restano "include": e' il filtro a escluderli (cosi' si puo' cambiarlo dalla web app)
    assert all(e["include"] for e in data["entries"])
    d1 = next(e for e in data["entries"] if e["path"].endswith("d1.jpg"))
    assert d1["duration"] > 0
    # la web app aggiunge l'esclusione di una fotocamera e un luogo personalizzato: sopravvivono alla ri-analisi
    canon = next(e["device"] for e in data["entries"] if e["path"].endswith("d3.jpg"))
    data["media_filter"]["exclude_devices"] = [canon]
    data["custom_places"] = [{"name": "Rifugio", "lat": 46.5, "lon": 11.9, "country": ""}]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert mv.main(base) == 0
    data = json.loads(manifest.read_text())
    assert data["media_filter"]["exclude_devices"] == [canon] and data["media_filter"]["date_from"] == "2026-07-29"
    assert data["custom_places"][0]["name"] == "Rifugio"
    loaded = mv.load_manifest(manifest)
    hit = mv.apply_media_filter(loaded["entries"], loaded["media_filter"])
    assert sorted(Path(e.path).name for e in hit) == ["d1.jpg", "d3.jpg"]
    assert web.count_in_video([e.to_dict() for e in mv.load_manifest(manifest)["entries"]], data["media_filter"]) == 2


def test_web_has_filter_ui_and_counts(tmp_path):
    wd = tmp_path / "progetti"
    wd.mkdir()
    ents = [_m("a.jpg", "2026-07-28T10:00").to_dict(), _m("b.jpg", "2026-07-29T10:00").to_dict(),
            _m("c.mp4", "2026-07-29T11:00", kind="video").to_dict()]
    forced = _m("d.jpg", "2026-07-29T12:00")
    forced.filter_override = True
    ents.append(forced.to_dict())
    (wd / "p.json").write_text(json.dumps({"app": mv.APP_NAME, "title": "P", "entries": ents,
                                           "media_filter": {"exclude_days": ["2026-07-29"]}}), encoding="utf-8")
    srv = web.make_server("127.0.0.1", 0, wd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        with urllib.request.urlopen(base + "/api/manifests", timeout=30) as r:
            j = json.loads(r.read())
        assert j["manifests"][0]["entries"] == 4 and j["manifests"][0]["included"] == 2  # a.jpg + d.jpg forzata
        with urllib.request.urlopen(base + "/", timeout=30) as r:
            html = r.read().decode()
        for s in ("⛔ Filtro media", "Fuori filtro", "FUORI FILTRO", "Periodo da includere", "Fasce orarie da escludere",
                  "Fotocamere / telefoni", "Escludi i media senza data", "Rimuovi filtro", "filter_override", "Includi mostrati", "Nel filtro"):
            assert s in html, s
    finally:
        srv.shutdown()
        srv.server_close()
