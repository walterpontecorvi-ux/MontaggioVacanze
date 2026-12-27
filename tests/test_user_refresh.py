# -*- coding: utf-8 -*-
"""Aggiorna lista (senza rianalizzare tutto) e rotazione dei video dentro il programma."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402

OLD = 1_750_000_000


def _photo(p: Path, seed: int, when: str):
    rng = np.random.default_rng(seed)
    img = Image.fromarray(rng.integers(0, 255, (6, 8, 3), np.uint8)).resize((640, 480), Image.BICUBIC)
    ex = Image.Exif()
    ex[306], ex[271], ex[272] = when, "Canon", "EOS"
    img.save(p, exif=ex, quality=92)
    os.utime(p, (OLD + seed, OLD + seed))


def _ff(*args):
    r = subprocess.run([mv.get_ffmpeg_exe(), "-y", "-loglevel", "error", *map(str, args)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def _video(p: Path, dur: float, when: str, mtime: int):
    """Meta' sinistra rossa, meta' destra blu: la rotazione si riconosce dai colori."""
    _ff("-f", "lavfi", "-i", f"color=red:s=160x180:d={dur}:r=15", "-f", "lavfi", "-i", f"color=blue:s=160x180:d={dur}:r=15",
        "-filter_complex", "hstack", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-metadata", f"creation_time={when}",
        "-metadata", "location=+41.9000+012.5000/", p)
    os.utime(p, (mtime, mtime))


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(mv.ScanCache.__init__, "__defaults__", (tmp_path / "scan.sqlite",))
    media = tmp_path / "media"
    media.mkdir()
    for i in range(4):
        _photo(media / f"IMG_{i}.jpg", i, f"2025:06:1{i} 10:00:00")
    _video(media / "VID_1.mp4", 2.0, "2025-06-11T12:00:00Z", OLD + 100)
    _video(media / "VID_2.mp4", 3.0, "2025-06-12T12:00:00Z", OLD + 200)
    man = tmp_path / "p.json"
    assert mv.main(["--media-dir", str(media), "--offline", "--no-map", "--dry-run", "--export-manifest", str(man)]) == 0
    return media, man


@pytest.fixture()
def analyzed(monkeypatch):
    """Nomi dei file analizzati davvero (non presi dalla cache)."""
    seen = []
    for name in ("analyze_photo", "analyze_video"):
        real = getattr(mv, name)
        monkeypatch.setattr(mv, name, lambda p, *a, _r=real, **k: (seen.append(p.name), _r(p, *a, **k))[1])
    return seen


def _load(man):
    return json.loads(man.read_text(encoding="utf-8"))


def _by_name(man):
    return {e["rel_path"]: e for e in _load(man)["entries"]}


def _edit(man, name, **kw):
    d = _load(man)
    e = next(x for x in d["entries"] if x["rel_path"] == name)
    e.update(kw)
    e["user_edits"] = sorted(set(e["user_edits"]) | set(kw))
    man.write_text(json.dumps(d), encoding="utf-8")


def _refresh(man, capsys):
    capsys.readouterr()
    assert mv.main(["--refresh-manifest", str(man)]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("[REFRESH]"))
    return {k: v for k, v in json.loads(line.split(" ", 1)[1]).items() if v}


def test_nothing_changed(project, capsys, analyzed):
    _, man = project
    before = man.read_text(encoding="utf-8")
    assert _refresh(man, capsys) == {}
    assert man.read_text(encoding="utf-8") == before and analyzed == []


def test_rename_keeps_edits_without_analysis(project, capsys, analyzed):
    media, man = project
    _edit(man, "IMG_1.jpg", location_name="Casa", include=False, note="mia", rotate_deg=90)
    order = [e["rel_path"] for e in _load(man)["entries"]]
    (media / "sub").mkdir()
    (media / "IMG_1.jpg").rename(media / "sub" / "tramonto.jpg")
    (media / "VID_1.mp4").rename(media / "ballo.mp4")
    assert _refresh(man, capsys) == {"renamed": 2}
    assert analyzed == []
    e = _by_name(man)["sub/tramonto.jpg"]
    assert (e["location_name"], e["include"], e["note"], e["rotate_deg"]) == ("Casa", False, "mia", 90)
    assert Path(e["path"]).exists() and e["prefix"] == "tramonto"
    new = {"IMG_1.jpg": "sub/tramonto.jpg", "VID_1.mp4": "ballo.mp4"}
    assert [x["rel_path"] for x in _load(man)["entries"]] == [new.get(n, n) for n in order]
    # la ri-analisi completa trova gia' tutto in cache, con le modifiche
    assert mv.main(["--media-dir", str(media), "--offline", "--no-map", "--dry-run", "--export-manifest", str(man)]) == 0
    assert analyzed == [] and _by_name(man)["sub/tramonto.jpg"]["location_name"] == "Casa"


def test_swapped_names(project, capsys, analyzed):
    media, man = project
    _edit(man, "IMG_0.jpg", note="zero")
    _edit(man, "IMG_2.jpg", note="due")
    (media / "IMG_0.jpg").rename(media / "x")
    (media / "IMG_2.jpg").rename(media / "IMG_0.jpg")
    (media / "x").rename(media / "IMG_2.jpg")
    assert _refresh(man, capsys) == {"renamed": 2} and analyzed == []
    assert _by_name(man)["IMG_2.jpg"]["note"] == "zero" and _by_name(man)["IMG_0.jpg"]["note"] == "due"


@pytest.mark.parametrize("name", ["VID_1.mp4", "VID_1_ruotato.mp4"])
def test_video_rotated_with_ffmpeg(project, capsys, analyzed, name):
    """Ruotato sullo stesso nome o su un nome nuovo, con l'originale eliminato e i metadati persi."""
    media, man = project
    _edit(man, "VID_1.mp4", location_name="Roma mia", rotate_deg=90)
    old = _by_name(man)["VID_1.mp4"]
    out = media.parent / "out.mp4"
    _ff("-i", media / "VID_1.mp4", "-vf", "transpose=1", "-map_metadata", "-1", out)
    (media / "VID_1.mp4").unlink()
    out.rename(media / name)
    res = _refresh(man, capsys)
    assert res == {"changed": 1, "reset": 1, **({} if name == "VID_1.mp4" else {"renamed": 1})}
    assert analyzed == [name]
    e = _by_name(man)[name]
    assert (e["width"], e["height"], e["is_vertical"], e["rotate_deg"]) == (180, 320, True, 0)
    for k in ("timestamp", "timestamp_source", "lat", "lon", "location_name", "city_name", "include", "duration"):
        assert e[k] == old[k], k
    assert _refresh(man, capsys) == {}
    # anche dopo una ri-analisi completa restano data e GPS che ffmpeg ha perso
    assert mv.main(["--media-dir", str(media), "--offline", "--no-map", "--dry-run", "--export-manifest", str(man)]) == 0
    assert (_by_name(man)[name]["timestamp"], _by_name(man)[name]["lat"]) == (old["timestamp"], old["lat"])


def test_backup_of_the_original_is_not_shown_twice(project, capsys):
    media, man = project
    (media / "VID_2.mp4").rename(media / "VID_2_orig.mp4")
    _ff("-i", media / "VID_2_orig.mp4", "-vf", "transpose=2", media / "VID_2.mp4")
    assert _refresh(man, capsys) == {"changed": 1, "added": 1}
    m = _by_name(man)
    assert m["VID_2.mp4"]["include"] and m["VID_2.mp4"]["is_vertical"]
    assert not m["VID_2_orig.mp4"]["include"] and m["VID_2_orig.mp4"]["ai_note"] == "Esclusa: sembra una copia di VID_2.mp4"


def test_added_and_removed(project, capsys, analyzed):
    media, man = project
    (media / "IMG_3.jpg").unlink()
    _photo(media / "nuova.jpg", 50, "2025:06:11 11:00:00")
    assert _refresh(man, capsys) == {"added": 1, "removed": 1}
    assert analyzed == ["nuova.jpg"]
    names = [e["rel_path"] for e in _load(man)["entries"]]
    assert "IMG_3.jpg" not in names and names.index("nuova.jpg") == names.index("IMG_1.jpg") + 1
    assert _by_name(man)["nuova.jpg"]["duration"] > 0


@pytest.mark.parametrize("cache", [True, False])
def test_project_saved_before_signatures(project, capsys, analyzed, tmp_path, cache):
    """Progetti gia' esistenti: niente firme nel manifest e, su un altro PC, nemmeno la cache."""
    media, man = project
    d = _load(man)
    for e in d["entries"]:
        del e["file_size"], e["file_mtime"]
    man.write_text(json.dumps(d), encoding="utf-8")
    if not cache:
        (tmp_path / "scan.sqlite").unlink()
    (media / "IMG_2.jpg").rename(media / "mare.jpg")
    im = Image.open(media / "IMG_0.jpg")
    im.transpose(Image.ROTATE_90).save(media / "IMG_0.jpg", exif=im.getexif())
    assert _refresh(man, capsys) == {"renamed": 1, "changed": 1}
    assert sorted(analyzed) == (["IMG_0.jpg"] if cache else ["IMG_0.jpg", "mare.jpg"])
    assert _by_name(man)["IMG_0.jpg"]["is_vertical"]


def test_unmounted_disk_does_not_empty_the_list(project, capsys):
    media, man = project
    before = man.read_text(encoding="utf-8")
    for p in media.iterdir():
        p.unlink()
    with pytest.raises(SystemExit):
        mv.main(["--refresh-manifest", str(man)])
    _photo(media / "altra.jpg", 60, "2025:06:11 11:00:00")
    with pytest.raises(SystemExit, match="Mancano 6 file su 6"):
        mv.main(["--refresh-manifest", str(man)])
    assert man.read_text(encoding="utf-8") == before


def _colors(img):
    """Colore (r/b) al centro dei quattro lati: sopra, destra, sotto, sinistra."""
    h, w = img.shape[:2]
    pts = [(h // 8, w // 2), (h // 2, w - w // 8), (h - h // 8, w // 2), (h // 2, w // 8)]
    return "".join("r" if int(img[y, x, 0]) > int(img[y, x, 2]) else "b" for y, x in pts)


@pytest.mark.parametrize("rot,top_bottom_or_sides", [(90, "rb"), (270, "br"), (180, "br")])
def test_video_rotation_in_final_video(project, rot, top_bottom_or_sides):
    media, _ = project
    e = mv.TimelineEntry(kind="video", path=str(media / "VID_1.mp4"), width=320, height=180, video_duration=2.0, video_end=2.0,
                         duration=2.0, rotate_deg=rot)
    seg = mv.VideoSegment(e, 640, 360, 15.0, {"vertical_bg": "black", "vertical_crop": 0.0}, mv.OverlayCache(640, 360),
                          mv.VideoReaderPool(), None)
    fr = seg.frame(0.5)
    assert fr.shape == (360, 640, 3)
    if rot == 180:
        c = _colors(fr)
        assert c[3] + c[1] == top_bottom_or_sides
    else:  # in verticale: colonna centrale larga 360*9/16, il resto e' sfondo nero
        assert seg.out == (202, 360) and fr[180, 100].max() < 40
        c = _colors(fr[:, 220:420])
        assert c[0] + c[2] == top_bottom_or_sides


def test_web_refresh_and_rotated_thumbnail(project, tmp_path):
    media, man = project
    srv = web.make_server("127.0.0.1", 0, tmp_path)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(url):
        with urllib.request.urlopen(base + url, timeout=60) as r:
            return r.read()

    try:
        q = "/api/thumb?size=160&t=0.5&path=" + urllib.parse.quote(str(media / "VID_1.mp4"))
        assert Image.open(BytesIO(get(q))).size == (160, 90)
        im = np.asarray(Image.open(BytesIO(get(q + "&rotate_deg=90"))).convert("RGB"))
        assert im.shape[:2] == (160, 90) and _colors(im)[0] == "r" and _colors(im)[2] == "b"
        (media / "IMG_1.jpg").rename(media / "alba.jpg")
        req = urllib.request.Request(base + "/api/run", json.dumps({"name": man.name, "mode": "refresh"}).encode())
        urllib.request.urlopen(req, timeout=60).read()
        for _ in range(300):
            job = json.loads(get("/api/job"))
            if job["status"] != "running":
                break
            time.sleep(0.2)
        assert job["status"] == "done" and job["result"]["renamed"] == 1, job["lines"]
        assert "alba.jpg" in _by_name(man)
    finally:
        srv.shutdown()
        srv.server_close()
