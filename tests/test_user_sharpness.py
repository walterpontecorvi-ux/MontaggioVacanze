# -*- coding: utf-8 -*-
"""Cursore "Nitidezza": rafforza i dettagli, senza aloni, grana o pelle ammorbidita che torna ruvida."""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402
from test_user_refresh import _by_name, _edit, project  # noqa: E402,F401
from test_user_soften import _face, _rough, finder  # noqa: E402,F401


def _soft_photo(w=1600, h=1000):
    """A sinistra un bordo e delle righe un po' morbidi, a destra cielo con grana leggera."""
    img = np.full((h, w, 3), (120, 150, 190), np.float32)
    img[:, :200] = 60
    for x in range(300, 700, 16):
        img[:, x:x + 8] = 90
    img = cv2.GaussianBlur(img, (0, 0), 1.2 * w / 1600)
    img[:, 900:] += np.random.default_rng(2).normal(0, 1.2, (h, w - 900, 1))
    return np.clip(img, 0, 255).astype(np.uint8)


def test_sharper_details_quiet_sky_no_halos():
    img = _soft_photo()
    before = img.copy()
    mid, full = mv.sharpen_image(img, 0.4), mv.sharpen_image(img, 1.0)
    assert np.array_equal(img, before)
    stripes = [float(i[400:600, 320:680].astype(float).std()) for i in (img, mid, full)]
    assert stripes[0] * 1.02 < stripes[1] < stripes[2]
    sky = [float(i[400:600, 1000:1500].astype(float).std(axis=(0, 1)).mean()) for i in (img, full)]
    assert sky[1] < sky[0] * 1.25
    edge = slice(150, 250)
    assert int(full[500, edge].max()) <= int(img[500, edge].max()) + 11
    assert int(full[500, edge].min()) >= int(img[500, edge].min()) - 11


def test_preview_matches_render_size():
    big = _soft_photo(3200, 2000)
    small = cv2.resize(big, (1600, 1000), interpolation=cv2.INTER_AREA)
    a = cv2.resize(mv.sharpen_image(big, 1.0), (1600, 1000), interpolation=cv2.INTER_AREA)
    b = mv.sharpen_image(small, 1.0)
    changed = np.abs(b[:, :800].astype(int) - small[:, :800]).mean()
    assert np.abs(a[:, :800].astype(int) - b[:, :800]).mean() < changed * 0.35


def test_field_is_cleaned_and_applied():
    assert mv.TimelineEntry.from_dict({"adj_sharpness": 7}).adj_sharpness == 1.0
    assert mv.TimelineEntry.from_dict({"adj_sharpness": -1}).adj_sharpness == 0.0
    assert mv.TimelineEntry.from_dict({}).adj_sharpness == 0.0  # progetti di prima
    img = _soft_photo()
    assert mv.sharpen_image(img, 0.0) is img
    out, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_sharpness": 1.0, "adj_auto": False})
    assert np.array_equal(out, mv.sharpen_image(img, 1.0))
    plain, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_contrast": 0.3})  # anche insieme ai colori
    both, _, _ = mv.apply_photo_edits_and_enhance(img, {"adj_contrast": 0.3, "adj_sharpness": 1.0})
    assert np.array_equal(both, mv.sharpen_image(plain, 1.0))
    assert web.parse_edits({"adj_sharpness": ["0.5"]})["adj_sharpness"] == 0.5


def test_softened_skin_stays_soft(finder):  # noqa: F811
    img = _face()
    edit = lambda **k: mv.apply_photo_edits_and_enhance(img, {"adj_auto": False, **k})[0]  # noqa: E731
    cheek, wall = (520, 480), (200, 700)
    soft, both, sharp = edit(adj_skin=1.0), edit(adj_skin=1.0, adj_sharpness=1.0), edit(adj_sharpness=1.0)
    assert _rough(both, *cheek) < _rough(soft, *cheek) * 1.1
    assert _rough(sharp, *cheek) > _rough(img, *cheek) * 1.2  # senza ammorbidire, il viso segue il resto
    assert _rough(both, *wall) > _rough(soft, *wall) * 1.2


def test_in_final_video_frame(tmp_path):
    Image.fromarray(_soft_photo()).save(tmp_path / "a.png")
    src = []
    for v in (0.0, 1.0):
        e = mv.TimelineEntry(path=str(tmp_path / "a.png"), kind="photo", duration=3.0, adj_sharpness=v, adj_auto=False)
        seg = mv.PhotoSegment(e, 640, 360, 0, {"straighten": True}, mv.OverlayCache(640, 360), None)
        seg.prepare()
        src.append(seg.src)
    assert np.abs(src[0].astype(int) - src[1]).max() > 5


def test_reanalyze_keeps_it(project):  # noqa: F811
    _media, man = project
    _edit(man, "IMG_1.jpg", adj_sharpness=0.6)
    assert mv.main(["--reanalyze-manifest", str(man), "--offline"]) == 0
    assert _by_name(man)["IMG_1.jpg"]["adj_sharpness"] == 0.6
