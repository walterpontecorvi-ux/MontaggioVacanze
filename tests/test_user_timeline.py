# -*- coding: utf-8 -*-
"""Ri-analizza (non tocca la timeline) e Nuova timeline (proposta automatica in un nuovo file _Vn.json)."""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402
from test_user_refresh import _by_name, _edit, _load, _photo, project  # noqa: E402,F401


def _save(man, d):
    man.write_text(json.dumps(d), encoding="utf-8")


def _worked_on(man):
    """Un progetto gia' lavorato: scelte dell'utente, scelte dell'AI diverse da quelle di oggi, ordine e mappe propri."""
    _edit(man, "IMG_0.jpg", include=False, note="✕ Esclusa dall'utente")
    _edit(man, "IMG_1.jpg", location_name="Casa mia", rotate_deg=90, duration=7.5)
    d = _load(man)
    for e in d["entries"]:
        if e["rel_path"] == "IMG_2.jpg":  # esclusa dall'analisi di allora, non dall'utente
            e.update(include=False, ai_note="Esclusa: budget musica", duration=3.33)
        if e["kind"] == "video":
            e.update(city_name="Rome", location_name="Rome, Italia")
            e["duration"] = 1.5
    d["entries"].insert(2, {"id": "map_a", "kind": "map", "include": True, "duration": 4.0, "location_name": "Rome → Baita", "city_name": "Baita",
                            "map_from": {"name": "Rome", "lat": 41.9, "lon": 12.5}, "map_to": {"name": "Baita", "lat": 45, "lon": 7}})
    d["entries"].append({"id": "map_b", "kind": "map", "include": True, "duration": 5.0, "location_name": "Verso Rome!", "city_name": "Rome",
                         "map_manual": True, "user_edits": ["location_name"], "map_from": {"name": "Baita", "lat": 45, "lon": 7},
                         "map_to": {"name": "Rome", "lat": 41.9, "lon": 12.5}})
    d["entries"].insert(0, d["entries"].pop(3))  # ordine diverso da quello per data
    d["custom_places"] = [{"name": "Baita", "lat": 45, "lon": 7}]
    d["title"], d["output"] = "Il mio viaggio", str(man.with_name("film.mp4"))
    _save(man, d)


@pytest.fixture()
def osm(monkeypatch):
    """OpenStreetMap simulato: con up=False non risponde."""
    state = {"up": True}
    place = {"location_name": "Roma, Italia", "city_name": "Roma", "country": "Italia", "district": "", "subdivision": ""}
    monkeypatch.setattr(mv.LocalItalianGeoDB, "osm_reverse", lambda self, lat, lon: {"city": "Roma"} if state["up"] else None)
    monkeypatch.setattr(mv.LocalItalianGeoDB, "lookup", lambda self, lat, lon, accuracy_m=None: dict(place))
    return state


TIMELINE = ("id", "kind", "rel_path", "include", "duration", "note", "ai_note", "timestamp", "rotate_deg", "video_start", "user_edits")


def _timeline(man):
    return [tuple(mv.TimelineEntry.from_dict(e).to_dict()[k] for k in TIMELINE) for e in _load(man)["entries"]]


def test_reanalyze_keeps_the_timeline(project, osm):  # noqa: F811
    _, man = project
    _worked_on(man)
    d = _load(man)
    for e in d["entries"]:
        if e.get("rel_path") == "IMG_1.jpg":
            e["quality_score"] = -1
    _save(man, d)
    before = _timeline(man)
    assert mv.main(["--reanalyze-manifest", str(man)]) == 0
    assert _timeline(man) == before
    m = {e["id"]: e for e in _load(man)["entries"]}
    names = _by_name(man)
    assert names["VID_1.mp4"]["location_name"] == "Roma, Italia" and names["IMG_1.jpg"]["location_name"] == "Casa mia"
    assert names["IMG_1.jpg"]["quality_score"] >= 0  # i dati dell'analisi si aggiornano
    assert m["map_a"]["location_name"] == "Roma → Baita" and m["map_a"]["map_from"]["name"] == "Roma"
    assert m["map_b"]["location_name"] == "Verso Rome!" and m["map_b"]["map_to"]["name"] == "Roma"
    assert _load(man)["title"] == "Il mio viaggio" and _load(man)["custom_places"]
    # una seconda volta non cambia piu' niente, nemmeno il backup
    text, bak = man.read_text(encoding="utf-8"), man.with_name("p.json.bak").read_text(encoding="utf-8")
    assert mv.main(["--reanalyze-manifest", str(man)]) == 0
    assert man.read_text(encoding="utf-8") == text and man.with_name("p.json.bak").read_text(encoding="utf-8") == bak


def test_reanalyze_without_network_keeps_place_names(project, osm):  # noqa: F811
    _, man = project
    _worked_on(man)
    osm["up"] = False
    assert mv.main(["--reanalyze-manifest", str(man)]) == 0
    assert _by_name(man)["VID_1.mp4"]["location_name"] == "Rome, Italia"


def test_new_timeline_goes_to_a_new_file(project, osm):  # noqa: F811
    media, man = project
    auto = [e["rel_path"] for e in _load(man)["entries"]]
    _worked_on(man)
    original = man.read_bytes()
    assert mv.main(["--new-timeline", str(man)]) == 0
    assert man.read_bytes() == original and not man.with_name("p.json.bak").exists()
    v2 = man.with_name("p_V2.json")
    e = _by_name(v2)
    assert [x["rel_path"] for x in _load(v2)["entries"] if x["kind"] != "map"] == auto
    assert e["IMG_0.jpg"]["include"] and e["IMG_2.jpg"]["include"] and e["IMG_0.jpg"]["note"] == ""
    assert e["IMG_1.jpg"]["duration"] != 7.5
    assert (e["IMG_1.jpg"]["location_name"], e["IMG_1.jpg"]["rotate_deg"]) == ("Casa mia", 90)
    assert sorted(e["IMG_1.jpg"]["user_edits"]) == ["location_name", "rotate_deg"]
    assert not any(x["id"] in ("map_a", "map_b") for x in _load(v2)["entries"])
    d = _load(v2)
    assert d["title"] == "Il mio viaggio" and Path(d["output"]).name == "film_V2.mp4" and d["custom_places"]
    assert d["options"] == _load(man)["options"]
    assert mv.main(["--new-timeline", str(v2)]) == 0 and man.with_name("p_V3.json").exists()


def test_version_numbers(tmp_path):
    def nxt(name):
        return mv.versioned_path(tmp_path / name).name
    assert nxt("mare.json") == "mare_V2.json"
    for n in ("mare.json", "mare_v2.json", "mare_V5.json", "mare_V5.json.bak", "mare_V9_bis.json", "maremma_V8.json"):
        (tmp_path / n).write_text("{}")
    assert nxt("mare.json") == nxt("mare_v2.json") == "mare_V6.json"
    assert nxt("estate_2025.json") == "estate_2025_V2.json"
    assert mv.versioned_path(tmp_path / "film_v3.mp4", 6).name == "film_V6.mp4"


def test_web_modes(project, tmp_path):  # noqa: F811
    media, man = project
    _worked_on(man)
    srv = web.make_server("127.0.0.1", 0, tmp_path)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(url, body):
        with urllib.request.urlopen(urllib.request.Request(base + url, json.dumps(body).encode()), timeout=60) as r:
            return json.loads(r.read())

    def wait():
        for _ in range(300):
            job = json.loads(urllib.request.urlopen(base + "/api/job", timeout=60).read())
            if job["status"] != "running":
                assert job["status"] == "done", job["lines"]
                return job
            time.sleep(0.2)

    try:
        before = _timeline(man)
        post("/api/run", {"name": man.name, "mode": "analyze"})  # anche da una pagina rimasta aperta con la versione vecchia
        with pytest.raises(urllib.error.HTTPError) as err:
            post("/api/manifest", {"name": man.name, "data": _load(man)})
        assert "in aggiornamento" in err.value.read().decode()
        assert wait()["mode"] == "reanalyze" and _timeline(man) == before
        original = man.read_bytes()
        post("/api/run", {"name": man.name, "mode": "new-timeline"})
        assert wait()["name"] == "p_V2.json" and (tmp_path / "p_V2.json").exists() and man.read_bytes() == original
        d = _load(man)
        d["entries"] = []
        _save(man, d)
        post("/api/run", {"name": man.name, "mode": "reanalyze"})  # progetto vuoto: e' la prima analisi
        assert wait()["mode"] == "analyze" and len(_by_name(man)) >= 6
    finally:
        srv.shutdown()
        srv.server_close()
