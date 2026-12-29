# -*- coding: utf-8 -*-
"""Cursore "Ammorbidisci visi": leviga la pelle, lascia stare occhi, bocca e sfondo (rilevatore finto, senza rete)."""
from __future__ import annotations

import json
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402
from test_user_refresh import _by_name, _edit, project  # noqa: E402,F401

W, H = 1200, 900
POINTS = [[530, 400], [670, 400], [600, 470], [550, 540], [650, 540]]


class FakeFinder:
    available = True

    def __init__(self, width=300):
        self.width = width

    def detect(self, img, max_side=640, min_area=None):
        return [{"box": [450 / W, 270 / H, self.width / W, 380 / H], "score": 0.9, "smile": 0.0,
                 "points": [[x / W, y / H] for x, y in POINTS]}]


def _face():
    """Viso con pelle ruvida, occhi e bocca su uno sfondo ruvido."""
    img = np.full((H, W, 3), (90, 130, 160), np.uint8)
    cv2.ellipse(img, (600, 460), (150, 190), 0, 0, 360, (205, 160, 135), -1)
    for x, y in POINTS[:2]:
        cv2.circle(img, (x, y), 14, (40, 30, 25), -1)
    cv2.ellipse(img, (600, 540), (50, 14), 0, 0, 360, (170, 60, 70), -1)
    noise = np.random.default_rng(1).normal(0, 9, (H, W, 1))
    return np.clip(img + noise, 0, 255).astype(np.uint8)


@pytest.fixture
def finder(monkeypatch):
    monkeypatch.setattr(mv, "_FACE_FINDER", FakeFinder())


def _rough(img, x, y, r=14):
    return float(img[y - r:y + r, x - r:x + r].astype(float).std(axis=(0, 1)).mean())


def test_softens_only_skin(finder):
    img = _face()
    before = img.copy()
    mid, full = mv.soften_faces(img, 0.4), mv.soften_faces(img, 1.0)
    assert np.array_equal(img, before)  # l'originale non si tocca
    cheek = (520, 480)
    assert _rough(full, *cheek) < _rough(mid, *cheek) < _rough(img, *cheek) * 0.9
    assert _rough(full, *cheek) < _rough(img, *cheek) * 0.5
    for x, y in (*POINTS[:2], (600, 540)):  # occhi e bocca
        assert np.abs(full[y - 8:y + 8, x - 8:x + 8].astype(int) - img[y - 8:y + 8, x - 8:x + 8]).mean() < 1.0
    assert np.array_equal(full[:200], img[:200]) and np.array_equal(full[:, :300], img[:, :300])  # sfondo
    assert abs(float(full[460:500, 500:540].mean()) - float(img[460:500, 500:540].mean())) < 2  # non schiarisce


def test_off_small_or_missing_faces(monkeypatch):
    img = _face()
    monkeypatch.setattr(mv, "_FACE_FINDER", FakeFinder(width=20))
    assert np.array_equal(mv.soften_faces(img, 1.0), img)
    monkeypatch.setattr(mv, "face_finder", lambda *a: pytest.fail("a zero non si cercano i visi"))
    assert mv.soften_faces(img, 0.0) is img


def test_field_is_cleaned_and_applied(finder):
    assert mv.TimelineEntry.from_dict({"adj_skin": 7}).adj_skin == 1.0
    assert mv.TimelineEntry.from_dict({"adj_skin": -1}).adj_skin == 0.0
    assert mv.TimelineEntry.from_dict({}).adj_skin == 0.0  # progetti di prima
    img = _face()
    out, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_skin": 1.0, "adj_auto": False})
    assert np.array_equal(out, mv.soften_faces(img, 1.0))


def test_in_final_video_frame(finder, tmp_path):
    Image.fromarray(_face()).save(tmp_path / "a.png")
    src = []
    for v in (0.0, 1.0):
        e = mv.TimelineEntry(path=str(tmp_path / "a.png"), kind="photo", duration=3.0, adj_skin=v, adj_auto=False)
        seg = mv.PhotoSegment(e, 640, 360, 0, {"straighten": True}, mv.OverlayCache(640, 360), None)
        seg.prepare()
        src.append(seg.src)
    assert np.abs(src[0].astype(int) - src[1]).max() > 5


def test_web_preview_and_face_count(finder, tmp_path):
    photo = tmp_path / "a.png"
    Image.fromarray(_face()).save(photo)
    srv = web.make_server("127.0.0.1", 0, tmp_path)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        q = "path=" + urllib.parse.quote(str(photo)) + "&adj_auto=false&adj_skin="
        get = lambda u: urllib.request.urlopen(base + u, timeout=20).read()  # noqa: E731
        assert get(f"/api/thumb?size=1200&{q}0") != get(f"/api/thumb?size=1200&{q}1")
        assert json.loads(get(f"/api/faces?{q}1")) == {"faces": 1}
    finally:
        srv.shutdown()


def test_reanalyze_keeps_it(project):  # noqa: F811
    _media, man = project
    _edit(man, "IMG_1.jpg", adj_skin=0.6)
    assert mv.main(["--reanalyze-manifest", str(man), "--offline"]) == 0
    assert _by_name(man)["IMG_1.jpg"]["adj_skin"] == 0.6
