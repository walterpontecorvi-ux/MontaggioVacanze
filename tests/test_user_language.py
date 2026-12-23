# -*- coding: utf-8 -*-
"""Lingua dell'interfaccia: scelta dal browser (Accept-Language) e completezza dei cataloghi lingue/*.json."""
from __future__ import annotations

import json
import re
import sys
import threading
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import manifest_editor_web as web  # noqa: E402

HTML_PART, JS_PART = web.INDEX_HTML.split("<script>", 1)
CATALOGS = sorted(web.LANG_DIR.glob("*.json"))
# testi uguali in tutte le lingue: marchi, sigle, simboli, valori tecnici
NEUTRAL = {"Manifest Studio", "🎬 Manifest Studio", "v__APP_VERSION__", "Beat-sync", "Offline", "blur", "dark", "black", "MP3", "🎵 MP3",
           "estate_2026.json", "FOTO", "/media/walter/HD/Foto", "/mnt/nas/Foto", "ETA", "s"}


class _StaticTexts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found, self.skip = set(), 0

    def handle_starttag(self, tag, attrs):
        self.skip += tag == "style"
        self.found.update(v for k, v in attrs if k in ("title", "placeholder") and v)

    def handle_endtag(self, tag):
        self.skip -= tag == "style"

    def handle_data(self, data):
        if not self.skip:
            self.found.add(" ".join(data.split()))


def static_texts():
    p = _StaticTexts()
    p.feed(HTML_PART)
    return {t for t in p.found if re.search(r"[^\W\d_]", t) and t not in NEUTRAL and not re.match(r"^[+-]\d", t)}


def _template_key(js: str, i: int) -> str:
    """Chiave del template che inizia in js[i] (dopo il backtick): ogni ${...} diventa {n}."""
    key, n = "", 0
    while js[i] != "`":
        if js.startswith("${", i):
            key, n, i = key + "{%d}" % n, n + 1, _skip_expr(js, i + 2)
        else:
            key, i = key + js[i], i + 1
    return key


def _skip_expr(js: str, i: int) -> int:
    depth = 1
    while depth:
        c = js[i]
        if c in "\"'":
            i = re.compile(r"(?:\\.|[^\\%s])*" % c).match(js, i + 1).end()
        elif c == "`":
            i += 1
            while js[i] != "`":
                i = _skip_expr(js, i + 2) if js.startswith("${", i) else i + 1
        else:
            depth += (c == "{") - (c == "}")
        i += 1
    return i


def script_texts():
    js = JS_PART.split("translatePage", 1)[1]  # dopo la definizione di T/TD
    keys = {json.loads('"' + m.group(1) + '"') for m in re.finditer(r'\bT\("((?:\\.|[^"\\])*)"\)', js)}
    return keys | {_template_key(js, m.end()) for m in re.finditer(r"\bT`", js)}


@pytest.mark.parametrize("accept,expected", [
    ("it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7", "it"), ("en-US,en;q=0.9,it;q=0.8", "en"), ("en-GB", "en"), ("IT", "it"),
    ("fr-FR,it;q=0.8,en;q=0.5", "it"), ("de-DE,de;q=0.9", "en"), ("en;q=0.3,it;q=0.8", "it"), ("it;q=0,en;q=0.1", "en"),
    ("", "it"), (None, "it"), ("*", "it")])
def test_pick_language(accept, expected):
    assert web.pick_language(accept, ["it", "en"]) == expected


def test_page_follows_browser_language(tmp_path):
    srv = web.make_server("127.0.0.1", 0, tmp_path)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/"

    def page(url=base, lang=None):
        req = urllib.request.Request(url, headers={"Accept-Language": lang} if lang else {})
        with urllib.request.urlopen(req, timeout=30) as r:
            assert r.headers["Vary"] == "Accept-Language"
            html = r.read().decode()
        i18n = json.loads(re.search(r"^const I18N=(\{.*\});$", html, re.M).group(1))
        assert f'<html lang="{i18n["lang"]}">' in html
        return i18n

    try:
        assert page() == {"lang": "it", "ui": {}, "data": {}}
        assert page(lang="it-IT,en;q=0.5")["lang"] == "it"
        en = page(lang="en-US,en;q=0.9")
        assert en["lang"] == "en" and en["ui"]["💾 Salva"] == "💾 Save"
        assert page(base + "?lang=it", "en-US")["lang"] == "it"
        assert page(base + "?lang=../../x", "en-US")["lang"] == "en"
    finally:
        srv.shutdown()
        srv.server_close()


def test_unreadable_catalog_falls_back_to_italian(tmp_path, monkeypatch):
    (tmp_path / "en.json").write_text("{rotto", encoding="utf-8")
    monkeypatch.setattr(web, "LANG_DIR", tmp_path)
    assert web.load_catalog("en") == {"ui": {}, "data": {}}


@pytest.mark.parametrize("path", CATALOGS, ids=lambda p: p.stem)
def test_catalog_is_complete(path):
    """Un testo nuovo nella pagina va aggiunto a ogni catalogo; una chiave non piu' usata va tolta."""
    cat = json.loads(path.read_text(encoding="utf-8"))
    used = static_texts() | script_texts()
    assert sorted(used - set(cat["ui"])) == [], "testi senza traduzione"
    assert sorted(set(cat["ui"]) - used) == [], "chiavi non piu' usate"
    for section in ("ui", "data"):
        for k, v in cat[section].items():
            assert v.strip(), k
            assert set(re.findall(r"\{\d+\}", k)) == set(re.findall(r"\{\d+\}", v)), f"segnaposto diversi: {k}"
            assert re.match(r"\s*", k).group() == re.match(r"\s*", v).group(), f"spazi iniziali diversi: {k!r}"


@pytest.mark.parametrize("path", CATALOGS, ids=lambda p: p.stem)
def test_server_errors_are_translated(path):
    """Ogni messaggio d'errore del server ha la traduzione nella sezione "data"."""
    src = (ROOT / "manifest_editor_web.py").read_text(encoding="utf-8").split('INDEX_HTML = r"""', 1)[0]
    msgs = re.findall(r'(?:raise (?:ValueError|RuntimeError)|self\._err)\(\s*f?"((?:[^"\\]|\\.)*)"(?:\s*f?"((?:[^"\\]|\\.)*)")?', src)
    data = {re.sub(r"\{\d+\}", "{}", k) for k in json.loads(path.read_text(encoding="utf-8"))["data"]}
    texts = {re.sub(r"\{[^{}]+\}", "{}", (a + b).replace("\\\\", "\\")) for a, b in msgs} - {"{}: {}"}
    assert len(texts) > 15 and sorted(texts - data) == []
