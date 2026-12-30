# -*- coding: utf-8 -*-
"""Colori (HDR, Display P3) e nitidezza dei video: clip sintetiche con i formati di iPhone, Nikon W300 e Sony RX10 IV."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import manifest_editor_web as web  # noqa: E402
import montaggio_vacanze as mv  # noqa: E402

PATCHES = np.array([[.5, .5, .5], [.75, .75, .75], [.6, .45, .35], [.35, .5, .65], [.3, .5, .3], [.7, .3, .25], [.1, .1, .1], [.9, .9, .85]])


@pytest.mark.parametrize("line,expected", [
    ("Stream #0:0[0x1](und): Video: hevc (Main 10) (hvc1 / 0x31637668), yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67), 1920x1080, 9000 kb/s",
     ("bt2020", "hlg")),  # iPhone HDR
    ("Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084, progressive), 3840x2160", ("bt2020", "pq")),
    ("Stream #0:0: Video: hevc (Main), yuvj420p(pc, smpte170m/smpte432/bt709), 1920x1440", ("smpte170m", "p3")),  # iPhone Display P3
    ("Stream #0:0: Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080", ("bt709", "")),
    ("Stream #0:0: Video: h264 (High), yuvj420p(pc, bt709), 3840x2160", ("bt709", "")),  # Nikon W300
    ("Stream #0:0: Video: h264 (High), yuv420p(tv, bt709/bt709/iec61966-2-4, progressive), 1920x1080", ("bt709", "")),  # Sony RX10 IV
    ("Stream #0:0: Video: h264 (High), yuv420p(progressive), 1920x1080", ("bt709", "")),  # senza indicazioni: HD = BT.709
    ("Stream #0:0: Video: mpeg4, yuv420p, 640x480", ("smpte170m", "")),
])
def test_parse_color(line, expected):
    c = mv.parse_video_color(line)
    assert (c.matrix, c.lut) == expected


def _clip(path: Path, colors: np.ndarray, matrix: str, prim: str, trc: str, rng: str, pix: str, tag: bool = True) -> Path:
    """Otto campi di colore (RGB gia' codificato 0..1) in un filmato quasi senza perdita."""
    w, h = 1280, 720
    img = np.zeros((h, w, 3), np.uint16)
    for i, c in enumerate(colors):
        img[(i // 4) * 360:(i // 4 + 1) * 360, (i % 4) * 320:(i % 4 + 1) * 320] = np.round(c * 65535)
    sws = {"bt2020nc": "bt2020"}.get(matrix, matrix)
    tags = f",setparams=range={rng}:colorspace={matrix}:color_primaries={prim}:color_trc={trc}"
    codec = ["-c:v", "libx265", "-x265-params", "log-level=error"] if pix.endswith("10le") else ["-c:v", "libx264"]
    res = mv.run_ffmpeg(["-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{w}x{h}", "-r", "30", "-i", "-",
                         "-vf", f"scale=out_color_matrix={sws}:out_range={rng}:flags=accurate_rnd,format={pix}" + (tags if tag else ""),
                         *codec, "-preset", "ultrafast", "-crf", "4", str(path)], timeout=60, input_bytes=img.tobytes() * 6)
    assert res.returncode == 0, res.stderr.decode()
    return path


def _read(path: Path, **kw) -> np.ndarray:
    r = mv.DirectFFmpegSegmentReader(path, 0.0, 0.2, 30.0, (1280, 720), **kw)
    try:
        fr = r.get_frame(0.0)
    finally:
        r.close()
    return _patches(fr)


def _patches(fr: np.ndarray) -> np.ndarray:
    h, w = fr.shape[:2]
    return np.array([fr[int(h * (.25 + .5 * (i // 4))), int(w * (.125 + .25 * (i % 4)))] for i in range(8)]) / 255.0


@pytest.mark.parametrize("kind,args", [
    ("hlg", ("bt2020nc", "bt2020", "arib-std-b67", "tv", "yuv420p10le")),
    ("pq", ("bt2020nc", "bt2020", "smpte2084", "tv", "yuv420p10le")),
    ("p3", ("smpte170m", "smpte432", "bt709", "pc", "yuvj420p")),
    ("", ("bt709", "bt709", "bt709", "pc", "yuvj420p")),
    ("", ("bt709", "bt709", "iec61966-2-4", "tv", "yuv420p")),
])
@pytest.mark.parametrize("sharpness,size", [("no", (640, 360)), ("forte", (640, 360)), ("forte", (1920, 1080))])
def test_reader_converts_colors(tmp_path, kind, args, sharpness, size):
    p = _clip(tmp_path / "v.mp4", PATCHES, *args)
    assert mv.video_color(p).lut == kind
    want = mv.convert_to_bt709(PATCHES, kind) if kind else PATCHES
    got = _read(p, out_size=size, sharpness=sharpness)
    assert np.abs(got - want).max() < 0.05 and np.abs(got - want).mean() < 0.006, (got - want).round(3)  # vicino a zero la tabella approssima
    assert np.abs(_patches(mv.probe_video_upright_frame(p, 0.0)) - want).max() < 0.05


def test_untagged_hd_is_bt709(tmp_path):
    p = _clip(tmp_path / "v.mp4", PATCHES, "bt709", "bt709", "bt709", "tv", "yuv420p", tag=False)
    assert np.abs(_read(p) - PATCHES).max() < 0.02


def test_thumbnail_matches_the_video(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "THUMB_DIR", tmp_path / "thumbs")
    p = _clip(tmp_path / "v.mp4", PATCHES, "bt2020nc", "bt2020", "arib-std-b67", "tv", "yuv420p10le")
    data = web.ThumbService().video(p, 640, 0.0)
    img = cv2.cvtColor(cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
    assert np.abs(_patches(img) - mv.convert_to_bt709(PATCHES, "hlg")).max() < 0.05


def test_hdr_tone_curve():
    ramp = np.repeat(np.linspace(0, 1, 200)[:, None], 3, axis=1)
    for kind in ("hlg", "pq"):
        out = mv.convert_to_bt709(ramp, kind)
        assert np.ptp(out, axis=1).max() < 1e-3 and np.all(np.diff(out[:, 0]) >= -1e-9)  # grigi neutri, mai invertiti
        assert out[0, 0] == 0 and out[-1, 0] == pytest.approx(1.0, abs=0.01)
    white = mv.convert_to_bt709(np.full((1, 3), 0.75), "hlg")[0, 0]
    assert 0.82 < white < 0.95  # il bianco normale resta chiaro ma lascia spazio alle alte luci


def test_hdr_is_more_saturated_than_before():
    sky = np.array([[.45, .55, .68]])
    sat = lambda c: float(np.ptp(c) / c.max())  # noqa: E731
    assert sat(mv.convert_to_bt709(sky, "hlg")) > 1.2 * sat(sky)


def test_lut_path_with_special_characters(tmp_path, monkeypatch):
    p = _clip(tmp_path / "v.mp4", PATCHES, "bt2020nc", "bt2020", "arib-std-b67", "tv", "yuv420p10le")
    monkeypatch.setattr(mv, "CACHE_ROOT", tmp_path / "l'anno: 2026, [prova]; ok")
    assert np.abs(_read(p) - mv.convert_to_bt709(PATCHES, "hlg")).max() < 0.05


def test_sharpness_levels(tmp_path):
    rng = np.random.default_rng(3)
    img = cv2.GaussianBlur(rng.integers(0, 256, (360, 640), np.uint8), (0, 0), 1.5)
    img = cv2.normalize(img, None, 40, 215, cv2.NORM_MINMAX)
    p = tmp_path / "v.mp4"
    mv.run_ffmpeg(["-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "640x360", "-r", "30", "-i", "-", "-c:v", "libx264", "-crf", "4",
                   "-pix_fmt", "yuv420p", str(p)], timeout=60, input_bytes=img.tobytes() * 3)
    lap = []
    for level in mv.VIDEO_SHARPNESS:
        r = mv.DirectFFmpegSegmentReader(p, 0.0, 0.1, 30.0, (640, 360), out_size=(1280, 720), sharpness=level)
        fr = r.get_frame(0.0)
        r.close()
        lap.append(cv2.Laplacian(fr[..., 1], cv2.CV_64F).var())
    assert lap == sorted(lap) and lap[2] > 1.3 * lap[0]
    assert mv.video_sharpen_amount("normale", 2.0) > mv.video_sharpen_amount("normale", 1.0) > mv.video_sharpen_amount("normale", 0.5) > 0


def test_sharpness_option():
    parser = mv.build_parser()
    args = parser.parse_args([])
    assert args.video_sharpness == "normale"
    mv.apply_options_to_args(args, {"video_sharpness": "forte"}, parser)
    assert args.video_sharpness == "forte" and mv.options_from_args(args)["video_sharpness"] == "forte"
    assert web.cli_flags_from_options({"video_sharpness": "leggera"}) == ["--video-sharpness", "leggera"]
    assert web.cli_flags_from_options({"video_sharpness": "boh"}) == []
    assert re.findall(r'value="(\w+)"', web.INDEX_HTML.split('id="f-vsharp"', 1)[1].split("</select>", 1)[0]) == list(mv.VIDEO_SHARPNESS)
