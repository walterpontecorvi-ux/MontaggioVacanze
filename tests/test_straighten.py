"""Raddrizzamento automatico: quali indizi bastano per correggere e quando la foto non va toccata."""
import os
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np
import pytest

os.environ.setdefault("MONTAGGIO_CACHE_DIR", tempfile.mkdtemp(prefix="mv_test_cache_"))  # cache isolata
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import montaggio_vacanze as mv  # noqa: E402

W, H = 1200, 800


def _tilted(img, deg):
    """Simula una fotocamera inclinata: la correzione attesa e' +deg."""
    return mv.rotate_and_crop_safe(img, -deg)


def _sea(shore_deg=None):
    img = np.full((H, W, 3), (150, 190, 235), np.uint8)
    img[int(H * 0.4):] = (30, 80, 120)
    if shore_deg is not None:  # battigia obliqua: linea lunga e netta, ma non e' l'orizzonte
        dy = np.tan(np.radians(shore_deg)) * W / 2
        cv2.fillPoly(img, [np.array([[0, H * 0.7 - dy], [W, H * 0.7 + dy], [W, H], [0, H]], np.int32)], (225, 205, 160))
    return img


def _facade(converge=0.0):
    """Palazzo con finestre; converge > 0: verticali che si stringono verso l'alto (ripresa dal basso)."""
    img = np.full((H, W, 3), (200, 180, 150), np.uint8)
    for r in range(4):
        for c in range(7):
            x, y = 90 + c * 155, 60 + r * 185
            cv2.rectangle(img, (x, y), (x + 80, y + 120), (50, 50, 60), -1)
    if converge:
        d = W * converge
        src = np.float32([[0, 0], [W, 0], [W, H], [0, H]])
        img = cv2.warpPerspective(img, cv2.getPerspectiveTransform(src, np.float32([[d, 0], [W - d, 0], [W, H], [0, H]])),
                                  (W, H), borderValue=(200, 180, 150))
    return img


@pytest.mark.parametrize("deg", [-5.0, -2.0, 1.5, 4.0])
@pytest.mark.parametrize("scene", [_sea(), _sea(shore_deg=6.0), _facade(), _facade(converge=0.06)],
                         ids=["mare", "mare_battigia", "facciata", "facciata_dal_basso"])
def test_tilt_is_recovered(scene, deg):
    assert mv.estimate_horizon_tilt_deg(_tilted(scene, deg)) == pytest.approx(deg, abs=0.5)


def test_level_photos_are_left_alone():
    for img in (_sea(), _sea(shore_deg=5.0), _facade(), _facade(converge=0.06)):
        assert mv.estimate_horizon_tilt_deg(img) == 0.0


def test_isolated_line_is_not_a_horizon():
    rng = np.random.default_rng(0)
    img = cv2.GaussianBlur(rng.integers(60, 190, (H, W, 3), dtype=np.uint8), (0, 0), 2)
    cv2.line(img, (200, 500), (700, 535), (255, 255, 255), 8)  # bordo di strada o di campo
    assert mv.estimate_horizon_tilt_deg(img) == 0.0


def test_empty_and_flat_images():
    assert mv.estimate_horizon_tilt_deg(np.zeros((0, 0, 3), np.uint8)) == 0.0
    assert mv.estimate_horizon_tilt_deg(np.full((300, 400, 3), 128, np.uint8)) == 0.0


def test_cached_analysis_recomputes_only_the_tilt(tmp_path, monkeypatch):
    """Una Ri-analisi dopo l'aggiornamento corregge le inclinazioni vecchie senza rifare l'analisi AI."""
    import json
    from PIL import Image

    media = tmp_path / "media"
    media.mkdir()
    Image.fromarray(_tilted(_sea(), 3.0)).save(media / "mare.jpg")
    monkeypatch.setattr(mv.ScanCache.__init__, "__defaults__", (tmp_path / "cache.sqlite",))
    manifest = tmp_path / "p.json"
    args = ["--media-dir", str(media), "-o", str(tmp_path / "v.mp4"), "--dry-run", "--offline", "--export-manifest", str(manifest)]

    def straighten():
        assert mv.main(args) == 0
        return [e["straighten_deg"] for e in json.loads(manifest.read_text())["entries"] if e["kind"] == "photo"]

    assert straighten() == [pytest.approx(3.0, abs=0.5)]
    cache = mv.ScanCache()
    path, params, data = cache.db.execute("SELECT path, params, data FROM scan").fetchone()
    old = json.loads(data)
    assert old.pop("tilt_algo") == mv.TILT_ALGO_VERSION
    old["auto_tilt_deg"] = old["straighten_deg"] = -6.0  # come se l'avesse stimata una versione precedente
    cache.put(Path(path), params, old)
    cache.close()
    monkeypatch.setattr(mv, "analyze_photo", lambda *a, **k: pytest.fail("analisi completa rifatta"))
    assert straighten() == [pytest.approx(3.0, abs=0.5)]
    monkeypatch.setattr(mv, "estimate_horizon_tilt_deg", lambda *a, **k: pytest.fail("inclinazione ricalcolata due volte"))
    assert straighten() == [pytest.approx(3.0, abs=0.5)]
