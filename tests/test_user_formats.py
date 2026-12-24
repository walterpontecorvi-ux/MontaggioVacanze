# -*- coding: utf-8 -*-
"""Formati di uscita: 1080p, 2K, 4K e YouTube."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402


def _args(*argv, options=None):
    parser = mv.build_parser()
    args = parser.parse_args(list(argv))
    mv.apply_options_to_args(args, options or {}, parser)
    return args


@pytest.mark.parametrize("argv,options,expected", [
    ([], {}, (1920, 1080, False)),
    (["--format", "2k"], {}, (2560, 1440, False)),
    (["--format", "4k"], {}, (3840, 2160, False)),
    (["--format", "youtube"], {}, (3840, 2160, True)),
    ([], {"resolution": "1920x1080", "output_format": "4k"}, (3840, 2160, False)),
    ([], {"resolution": "2560x1440"}, (2560, 1440, False)),  # progetti salvati prima dei formati
    ([], {"resolution": "2560x1440", "output_format": "youtube"}, (3840, 2160, True)),
    (["--format", "1080p"], {"output_format": "4k"}, (1920, 1080, False)),  # la CLI vince sul manifest
    (["--resolution", "1280x720"], {"output_format": "4k"}, (1280, 720, False)),
    ([], {"output_format": "8k"}, (1920, 1080, False)),
])
def test_output_size(argv, options, expected):
    assert mv.output_size(_args(*argv, options=options)) == expected


def test_format_survives_reanalysis():
    flags = web.cli_flags_from_options({"output_format": "youtube"})
    assert mv.options_from_args(_args(*flags))["output_format"] == "youtube"
    assert web.cli_flags_from_options({"output_format": "boh"}) == []


def test_page_has_one_format_menu_and_one_render_button():
    header = web.INDEX_HTML.split("<header>", 1)[1].split("</header>", 1)[0]
    menu, after = header.split('id="f-format"', 1)[1].split("</select>", 1)
    assert re.findall(r'value="(\w+)"', menu) == ["360p", "720p", *mv.OUTPUT_FORMATS]
    assert re.findall(r'<button id="([\w-]+)"', after) == ["btn-render"]
    assert "btn-preview" not in web.INDEX_HTML and web.INDEX_HTML.count('id="f-format"') == 1


def _encode(tmp_path, youtube):
    class Clip:
        def get_frame(self, t):
            f = np.zeros((180, 320, 3), np.uint8)
            f[:] = (200, 40, 40)
            f[:, int(t * 100):int(t * 100) + 20] = (40, 200, 40)
            return f

    wav, out = tmp_path / "a.wav", tmp_path / "v.mp4"
    mv.write_wav(wav, np.zeros((88200, 2), np.float32))
    mv.encode_mp4(Clip(), out, 320, 180, 30.0, 2.0, wav, None, "libx264", "veryfast", False, youtube)
    info = mv.run_ffmpeg(["-i", str(out)], timeout=30).stderr.decode("utf-8", "replace")
    return out, info


def test_youtube_file_structure(tmp_path):
    out, info = _encode(tmp_path, True)
    assert "h264 (High)" in info and re.search(r"yuv420p\(tv, bt709", info) and "48000 Hz" in info
    data = out.read_bytes()
    assert b"elst" not in data and data.index(b"moov") < data.index(b"mdat")
    log = mv.run_ffmpeg(["-i", str(out), "-vf", "showinfo", "-an", "-f", "null", "-"], timeout=60).stderr.decode("utf-8", "replace")
    frames = re.findall(r"iskey:(\d).*?type:(\w)", log)
    keys = [i for i, f in enumerate(frames) if f[0] == "1"]
    assert len(frames) == 60 and keys[0] == 0 and max(np.diff(keys + [60])) <= 15  # un fotogramma chiave ogni mezzo secondo
    assert "B" in {t for _, t in frames} and "BBB" not in "".join(t for _, t in frames)


def test_colors_survive_the_encode(tmp_path):
    """I colori riletti con la matrice BT.709 (quella usata dai lettori per l'HD) restano quelli dei fotogrammi."""
    out, info = _encode(tmp_path, False)
    assert re.search(r"yuv420p\(tv, bt709", info)
    raw = mv.run_ffmpeg(["-loglevel", "error", "-i", str(out), "-frames:v", "1", "-vf", "scale=in_color_matrix=bt709", "-f", "rawvideo",
                         "-pix_fmt", "rgb24", "-"], timeout=30).stdout
    px = np.frombuffer(raw, np.uint8).reshape(180, 320, 3)[90, 280]
    assert np.abs(px.astype(int) - (200, 40, 40)).max() <= 5


def test_large_formats_scale_graphics_and_caches():
    assert mv.px_scale(720) == mv.px_scale(1080) == 1.0 and mv.px_scale(2160) == 2.0
    assert mv.cache_slots(60, 1280, 720) == mv.cache_slots(60, 1920, 1080) == 60
    assert mv.cache_slots(60, 3840, 2160) == 15
