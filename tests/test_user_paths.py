"""Progetti fuori dalla cartella del codice, radici media portabili tra PC, nuova cartella dal selettore (v5.8)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("MONTAGGIO_CACHE_DIR", tempfile.mkdtemp(prefix="mv_test_cache_"))  # nessun download reale
sys.path.insert(0, str(ROOT))

import montaggio_vacanze as mv  # noqa: E402
import manifest_editor_web as web  # noqa: E402


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("MONTAGGIO_STUDIO_SETTINGS", str(tmp_path / "cfg" / "studio.json"))
    monkeypatch.setenv("MONTAGGIO_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.delenv("MONTAGGIO_MEDIA_ROOTS", raising=False)
    monkeypatch.delenv("MONTAGGIO_OUTPUT_DIR", raising=False)


def _manifest(media_dir: Path, music_dir: Path, out: Path):
    return {"app": mv.APP_NAME, "version": mv.MANIFEST_VERSION, "media_dir": str(media_dir), "music_dir": str(music_dir),
            "output": str(out), "entries": [
                {"id": "a", "kind": "photo", "path": str(media_dir / "g1" / "a.jpg"), "rel_path": "g1/a.jpg"},
                {"id": "m", "kind": "map", "path": "", "rel_path": ""}],
            "music": [{"path": str(music_dir / "s.mp3"), "name": "s.mp3"}]}


def _touch(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


def test_default_dirs_and_code_dir_guard(tmp_path):
    assert mv.default_data_dir() == tmp_path / "dati"
    assert mv.default_projects_dir() == tmp_path / "dati" / "progetti"
    assert mv.is_inside_code_dir(mv.APP_DIR) and mv.is_inside_code_dir(mv.APP_DIR / "tests")
    assert not mv.is_inside_code_dir(tmp_path)
    assert (ROOT / ".gitignore").is_file()


def test_portable_roots_between_two_pcs(tmp_path):
    pc_a, pc_b = tmp_path / "pcA" / "Foto", tmp_path / "pcB" / "nas" / "Foto"
    mus_a, mus_b = tmp_path / "pcA" / "Musica", tmp_path / "pcB" / "Musica"
    for base, mus in ((pc_a, mus_a), (pc_b, mus_b)):
        _touch(base / "2025" / "Sicilia" / "g1" / "a.jpg")
        _touch(mus / "sub" / "s.mp3")
    roots_a = {"FOTO": str(pc_a), "MUSICA": str(mus_a)}
    roots_b = {"FOTO": str(pc_b), "MUSICA": str(mus_b), "VIDEO": str(tmp_path / "pcB")}
    data = _manifest(pc_a / "2025" / "Sicilia", mus_a, pc_a / "out.mp4")
    data["music"][0]["path"] = str(mus_a / "sub" / "s.mp3")
    mv.make_manifest_portable(data, roots_a)
    assert data["portable"]["media_dir"] == {"root": "FOTO", "rel": "2025/Sicilia"}
    assert data["portable"]["music_dir"] == {"root": "MUSICA", "rel": ""}
    assert data["portable"]["output"] == {"root": "FOTO", "rel": "out.mp4"}
    # sul PC B le radici hanno altri percorsi: tutto torna locale
    on_b = mv.localize_manifest_dict(json.loads(json.dumps(data)), roots_b)
    assert on_b["media_dir"] == str(pc_b / "2025" / "Sicilia")
    assert Path(on_b["entries"][0]["path"]).resolve() == (pc_b / "2025" / "Sicilia" / "g1" / "a.jpg").resolve()
    assert on_b["entries"][1]["path"] == ""  # le mappe non si toccano
    assert on_b["music"][0]["path"] == str(mus_b / "sub" / "s.mp3")
    assert on_b["output"] == str(pc_b / "out.mp4")
    # salvato sul PC B e riaperto sul PC A: nessun "ping-pong", i riferimenti restano gli stessi
    mv.make_manifest_portable(on_b, roots_b)
    assert on_b["portable"]["media_dir"] == {"root": "FOTO", "rel": "2025/Sicilia"}
    back = mv.localize_manifest_dict(json.loads(json.dumps(on_b)), roots_a)
    assert back["media_dir"] == str(pc_a / "2025" / "Sicilia")
    assert Path(back["entries"][0]["path"]).resolve() == (pc_a / "2025" / "Sicilia" / "g1" / "a.jpg").resolve()


def test_portable_kept_when_root_unknown_here_and_rebase_without_roots(tmp_path):
    data = _manifest(Path("/non/esiste/Foto/2025"), Path("/non/esiste/Musica"), Path("/non/esiste/out.mp4"))
    data["portable"] = {"media_dir": {"root": "FOTO", "rel": "2025"}}
    mv.make_manifest_portable(data, {})  # qui la radice FOTO non c'e': il riferimento resta
    assert data["portable"]["media_dir"]["root"] == "FOTO"
    # senza radici: basta cambiare media_dir e i file si ritrovano col percorso relativo
    newmd = tmp_path / "copia"
    _touch(newmd / "g1" / "a.jpg")
    data["media_dir"] = str(newmd)
    mv.localize_manifest_dict(data, {})
    assert Path(data["entries"][0]["path"]).resolve() == (newmd / "g1" / "a.jpg").resolve()
    # se la cartella scelta esiste qui e non sta sotto una radice, il vecchio riferimento si toglie
    mv.make_manifest_portable(data, {})
    assert "media_dir" not in (data.get("portable") or {})


def test_media_roots_env_and_settings(monkeypatch, tmp_path):
    mv.save_settings({"media_roots": {"foto": "/a/b", "bad name!": "/x"}})
    monkeypatch.setenv("MONTAGGIO_MEDIA_ROOTS", "MUSICA=/m;FOTO=/c")
    assert mv.load_media_roots() == {"FOTO": "/c", "MUSICA": "/m"}


def test_migrate_projects_from_code_like_dir(tmp_path):
    src, dst = tmp_path / "codice", tmp_path / "dati" / "progetti"
    src.mkdir()
    (src / "montaggio_vacanze.py").write_text("# codice")
    (src / "altro.json").write_text('{"non": "progetto"}')
    d = _manifest(tmp_path / "Foto", tmp_path / "Mus", src / "viaggio.mp4")
    (src / "viaggio.json").write_text(json.dumps(d))
    (src / "viaggio.json.bak").write_text(json.dumps(d))
    for n in ("viaggio.mp4", "viaggio_preview.mp4", "viaggio.log", "viaggio_capitoli.txt"):
        (src / n).write_bytes(b"v")
    (dst).mkdir(parents=True)
    (dst / "viaggio.json").write_text(json.dumps(d))  # nome gia' occupato: niente sovrascrittura
    res = mv.migrate_projects(src, dst)
    assert res["moved"] == ["viaggio_2.json"] and not res["errors"]
    assert sorted(res["outputs"]) == ["viaggio.log", "viaggio.mp4", "viaggio_capitoli.txt", "viaggio_preview.mp4"]
    assert sorted(p.name for p in src.iterdir()) == ["altro.json", "montaggio_vacanze.py"]
    moved = json.loads((dst / "viaggio_2.json").read_text())
    assert moved["output"] == str(dst.resolve() / "viaggio.mp4")
    assert (dst / "viaggio_2.json.bak").exists() and (dst / "viaggio.mp4").exists()


def _post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _get(base, path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.loads(r.read())


def test_web_data_dir_mkdir_roots_and_localized_manifest(tmp_path):
    # cartella del codice come --workdir (vecchio servizio systemd): si usa la cartella dati
    srv = web.make_server("127.0.0.1", 0, web.SCRIPT_DIR)
    assert srv.RequestHandlerClass.workdir == (tmp_path / "dati" / "progetti").resolve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        code, j = _post(base, "/api/workdir", {"path": str(web.SCRIPT_DIR)})
        assert code == 400 and "codice" in j["error"]
        # nuova cartella dal selettore
        code, j = _post(base, "/api/mkdir", {"parent": str(tmp_path), "name": "Vacanze 2026"})
        assert code == 200 and Path(j["path"]).is_dir()
        assert _post(base, "/api/mkdir", {"parent": str(tmp_path), "name": "Vacanze 2026"})[0] == 400
        assert _post(base, "/api/mkdir", {"parent": str(tmp_path), "name": "../fuori"})[0] == 400
        assert _post(base, "/api/mkdir", {"parent": "relativa", "name": "x"})[0] == 400
        # radici media e manifest adattato a questo PC
        here = tmp_path / "qui" / "Foto"
        _touch(here / "2025" / "g1" / "a.jpg")
        code, j = _post(base, "/api/media-roots", {"roots": [{"name": "foto", "path": str(here)}, {"name": "", "path": ""}]})
        assert code == 200 and j["roots"] == [{"name": "FOTO", "path": str(here), "exists": True, "env": False}]
        assert _post(base, "/api/media-roots", {"roots": [{"name": "X Y", "path": "/a"}]})[0] == 400
        wd = srv.RequestHandlerClass.workdir
        d = _manifest(Path("/altro/pc/Foto/2025"), Path("/altro/pc/Musica"), Path("/altro/pc/out.mp4"))
        d["portable"] = {"media_dir": {"root": "FOTO", "rel": "2025"}}
        (wd / "viaggio.json").write_text(json.dumps(d))
        m = _get(base, "/api/manifest?name=viaggio.json")
        assert m["media_dir"] == str(here / "2025") and m["_local"]["media_dir_exists"] and m["_local"]["missing"] == 0
        lst = _get(base, "/api/manifests")
        assert lst["manifests"][0]["media_dir"] == str(here / "2025") and lst["legacy"] == []
        # il salvataggio toglie _local e scrive i riferimenti portabili
        assert _post(base, "/api/manifest", {"name": "viaggio.json", "data": m})[0] == 200
        saved = json.loads((wd / "viaggio.json").read_text())
        assert "_local" not in saved and saved["portable"]["media_dir"] == {"root": "FOTO", "rel": "2025"}
        html = urllib.request.urlopen(base + "/", timeout=30).read().decode()
        assert "b-mkbtn" in html and "m-roots" in html and "p-legacy" in html
    finally:
        srv.shutdown()
        srv.server_close()


def test_output_dir_env_settings_and_rebase(monkeypatch, tmp_path):
    assert mv.load_output_dir() is None
    video = tmp_path / "MyVideo"
    mv.save_settings({"output_dir": str(video)})
    assert mv.load_output_dir() == video
    gone = _manifest(tmp_path / "F", tmp_path / "M", Path("/altro/pc/out.mp4"))
    # cartella video non montata: il manifest non cambia
    assert mv.localize_manifest_dict(dict(gone))["output"] == "/altro/pc/out.mp4"
    video.mkdir()
    assert mv.localize_manifest_dict(dict(gone))["output"] == str(video / "out.mp4")
    # un output la cui cartella esiste qui resta dov'e'
    here = _manifest(tmp_path / "F", tmp_path / "M", tmp_path / "mio.mp4")
    assert mv.localize_manifest_dict(here)["output"] == str(tmp_path / "mio.mp4")
    monkeypatch.setenv("MONTAGGIO_OUTPUT_DIR", str(tmp_path))
    assert mv.load_output_dir() == tmp_path


def test_web_output_dir_default_and_unmounted(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(web.JobManager, "start", lambda self, mode, name, cmd, out: started.append((mode, out)))
    srv = web.make_server("127.0.0.1", 0, tmp_path / "dati" / "progetti")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    video, foto = tmp_path / "MyVideo", tmp_path / "Foto"
    foto.mkdir()
    try:
        assert _post(base, "/api/media-roots", {"roots": [], "output_dir": str(video)})[0] == 400  # non esiste
        video.mkdir()
        code, j = _post(base, "/api/media-roots", {"roots": [], "output_dir": str(video)})
        assert code == 200 and j["output_dir"] == {"path": str(video), "exists": True, "env": False}
        assert _post(base, "/api/media-roots", {"roots": []})[1]["output_dir"]["path"] == str(video)  # assente = invariata
        assert _get(base, "/api/manifests")["output_dir"] == str(video)
        assert _post(base, "/api/new-project", {"name": "mare.json", "media_dir": str(foto)})[0] == 200
        assert _get(base, "/api/manifest?name=mare.json")["output"] == str(video / "mare.mp4")
        assert _post(base, "/api/run", {"name": "mare.json", "mode": "render"})[0] == 200
        assert started[-1] == ("render", str(video / "mare.mp4"))
        # disco non montato: niente cartella creata al suo posto
        video.rmdir()
        n = len(started)
        for mode in ("render", "preview"):
            code, j = _post(base, "/api/run", {"name": "mare.json", "mode": mode})
            assert code == 400 and str(video) in j["error"]
        assert len(started) == n and not video.exists()
        assert _post(base, "/api/media-roots", {"roots": [], "output_dir": ""})[1]["output_dir"]["path"] == ""
        assert _post(base, "/api/new-project", {"name": "monti.json", "media_dir": str(foto)})[0] == 200
        assert Path(_get(base, "/api/manifest?name=monti.json")["output"]).parent == srv.RequestHandlerClass.workdir
    finally:
        srv.shutdown()
        srv.server_close()
