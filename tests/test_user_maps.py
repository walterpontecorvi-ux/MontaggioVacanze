"""Mappe inserite a mano dall'utente tra due elementi a scelta (v5.5)."""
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


def _p(name, lat=None, lon=None, city=""):
    return mv.TimelineEntry(id=name, kind="photo", path=f"/x/{name}", lat=lat, lon=lon, city_name=city)


def _map(mid, a, b, manual=True):
    return mv.TimelineEntry(id=mid, kind="map", map_manual=manual, duration=4.0,
                            map_from={"name": a[0], "lat": a[1], "lon": a[2]}, map_to={"name": b[0], "lat": b[1], "lon": b[2]})


ROMA, NAPOLI = ("Roma", 41.9, 12.5), ("Napoli", 40.85, 14.27)


def _write(path, entries):
    path.write_text(json.dumps({"app": mv.APP_NAME, "entries": [e.to_dict() for e in entries]}), encoding="utf-8")


def test_manual_maps_survive_reanalysis_in_place(tmp_path):
    old = tmp_path / "m.json"
    _write(old, [_p("a"), _map("mapu_1", ROMA, NAPOLI), _map("map_auto", ROMA, NAPOLI, manual=False), _p("b"),
                 _p("c"), _map("mapu_2", NAPOLI, ROMA), _p("gone"), _p("d"), _map("mapu_end", ROMA, ROMA)])
    # nuova analisi: 'gone' non c'e' piu', una mappa automatica ricalcolata davanti a 'b'
    new = [_p("a"), _map("map_auto", ROMA, NAPOLI, manual=False), _p("b"), _p("c"), _p("d")]
    assert mv.restore_manual_maps(new, old) == 3
    assert [e.id for e in new] == ["a", "mapu_1", "b", "c", "mapu_2", "d", "mapu_end"]
    assert mv.restore_manual_maps(new, old) == 0  # idempotente


def test_manual_map_kept_by_cli_reanalysis(tmp_path):
    from PIL import Image
    media = tmp_path / "media"
    media.mkdir()
    t0 = dt.datetime(2026, 7, 28, 10, 0)
    for i in range(3):
        ex = Image.Exif()
        ex[306] = (t0 + dt.timedelta(hours=i)).strftime("%Y:%m:%d %H:%M:%S")
        Image.fromarray(np.full((120, 180, 3), 90 + i * 40, np.uint8)).save(media / f"p{i}.jpg", exif=ex)
    manifest = tmp_path / "p.json"
    base = ["--media-dir", str(media), "-o", str(tmp_path / "v.mp4"), "--dry-run", "--export-manifest", str(manifest),
            "--offline", "--no-map"]
    assert mv.main(base) == 0
    data = json.loads(manifest.read_text())
    m = _map("mapu_x", ROMA, NAPOLI).to_dict()
    data["entries"].insert(2, m)  # tra p1 e p2
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert mv.main(base) == 0
    ids = [Path(e["path"]).name or e["id"] for e in json.loads(manifest.read_text())["entries"]]
    assert ids == ["p0.jpg", "p1.jpg", "mapu_x", "p2.jpg"]


def test_map_segment_route_and_single_place():
    W, H = 320, 180
    route = mv.MapSegment(_map("r", ROMA, NAPOLI), W, H, None, offline=True)
    f0, f1 = route.frame(0.0), route.frame(route.duration)
    assert f1.shape == (H, W, 3) and not route.single and not np.array_equal(f0, f1)  # la rotta si disegna
    single = mv.MapSegment(_map("s", ROMA, ROMA), W, H, None, offline=True)
    assert single.frame(1.0).shape == (H, W, 3) and single.single
    only_to = mv.TimelineEntry(id="t", kind="map", map_manual=True, duration=4.0, map_to={"name": "Bari", "lat": 41.1, "lon": 16.9})
    seg = mv.MapSegment(only_to, W, H, None, offline=True)
    assert seg.frame(2.0).shape == (H, W, 3) and seg.single


def test_manual_maps_rendered_even_with_no_map():
    args = mv.build_parser().parse_args(["--media-dir", "/tmp", "--no-map", "--offline"])
    entries = [_map("mapu_1", ROMA, NAPOLI), _map("map_auto", ROMA, NAPOLI, manual=False)]
    segs, pool = mv.build_segments(entries, args, 320, 180, 15.0, "T", "", None, None)
    pool.close_all()
    maps = [s for s in segs if isinstance(s, mv.MapSegment)]
    assert [s.entry.id for s in maps] == ["mapu_1"]


def test_web_map_preview_and_ui(tmp_path):
    wd = tmp_path / "progetti"
    wd.mkdir()
    srv = web.make_server("127.0.0.1", 0, wd)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        html = urllib.request.urlopen(base + "/", timeout=30).read().decode()
        for s in ("🗺＋", 'id="mp-from"', 'id="mp-to"', "Elimina questa mappa", "Un luogo che non è nelle foto"):
            assert s in html, s
        q = "fn=Roma&fa=41.9&fo=12.5&tn=Napoli&ta=40.85&to=14.27&w=400"
        with urllib.request.urlopen(base + "/api/map-preview?" + q, timeout=60) as r:
            body = r.read()
            assert r.status == 200 and r.headers["Content-Type"] == "image/jpeg" and body[:2] == b"\xff\xd8"
        try:
            urllib.request.urlopen(base + "/api/map-preview?fa=x", timeout=30)
            raise AssertionError("doveva fallire")
        except urllib.error.HTTPError as e:
            assert e.code >= 400
    finally:
        srv.shutdown()
        srv.server_close()
