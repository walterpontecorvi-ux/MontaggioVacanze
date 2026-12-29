# -*- coding: utf-8 -*-
"""Correzioni d'orario di una fotocamera valide solo in un periodo (time_ranges)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import montaggio_vacanze as mv  # noqa: E402
from test_user_refresh import _by_name, _load, project  # noqa: E402,F401

SONY, PHONE = "Sony RX10M4", "Pixel 8"


def _e(ts, device=SONY, **kw):
    return mv.TimelineEntry(id=ts, kind=kw.pop("kind", "photo"), path=f"/m/{device}{ts}", timestamp=ts, timestamp_source="exif",
                            device=device, **kw)


def _rng(a, b, off, device=SONY):
    return {"device": device, "from": a, "to": b, "offset": off}


def _times(entries, offsets, ranges):
    mv.apply_time_corrections(entries, offsets, ranges)
    return [e.timestamp[5:16] for e in entries]


def test_only_that_camera_and_that_day():
    es = [_e("2025-07-26T23:59:59"), _e("2025-07-27T00:00:00"), _e("2025-07-27T23:59:59"), _e("2025-07-28T00:00:00"),
          _e("2025-07-27T12:00:00", PHONE)]
    day = [_rng("2025-07-27", "2025-07-27", "+2h")]
    want = ["07-26T23:59", "07-27T02:00", "07-28T01:59", "07-28T00:00", "07-27T12:00"]
    assert _times(es, {}, day) == want
    assert _times(es, {}, day) == want  # il file finito nel giorno dopo resta nel periodo: conta l'orario originale
    assert _times(es, {}, []) == ["07-26T23:59", "07-27T00:00", "07-27T23:59", "07-28T00:00", "07-27T12:00"]


def test_interval_is_minute_inclusive_and_beats_whole_camera():
    es = [_e("2025-07-29T13:59:59"), _e("2025-07-29T14:00:00"), _e("2025-07-29T18:30:59"), _e("2025-07-29T18:31:00")]
    r = [_rng("2025-07-29T14:00", "2025-07-29T18:30", -3600)]
    assert _times(es, {}, r) == ["07-29T13:59", "07-29T13:00", "07-29T17:30", "07-29T18:31"]
    assert _times(es, {SONY: "+1d"}, r) == ["07-30T13:59", "07-29T13:00", "07-29T17:30", "07-30T18:31"]
    r[0]["offset"] = 0  # in quel periodo la fotocamera era giusta
    assert _times(es, {SONY: "+1d"}, r) == ["07-30T13:59", "07-29T14:00", "07-29T18:30", "07-30T18:31"]


def test_last_overlapping_range_wins_and_manual_beats_all():
    es = [_e("2025-07-27T10:00:00"), _e("2025-07-27T15:00:00"), _e("2025-07-27T15:30:00", timestamp_manual="2025-07-01T08:00:00")]
    r = [_rng("2025-07-27", "2025-07-27", 3600), _rng("2025-07-27T14:00", "2025-07-27T16:00", 7200)]
    assert _times(es, {}, r) == ["07-27T11:00", "07-27T17:00", "07-01T08:00"]


def test_broken_ranges_are_ignored():
    bad = [None, "x", {}, _rng("", "", 60), _rng("boh", "2025-07-27", 60), _rng("2025-07-27", "2025-07-27", "due ore"),
           _rng("2025-13-45", "2025-07-27", 60)]
    assert mv.normalize_time_ranges(bad) == [] == mv.normalize_time_ranges({"a": 1})
    assert _times([_e("2025-07-27T10:00:00")], {}, bad) == ["07-27T10:00"]
    assert _times([_e("2025-07-27T10:00:00")], {}, [_rng("", "2025-07-27", 60)]) == ["07-27T10:01"]  # aperto da un lato


def _pair(photo_ts="2025-06-01T10:00:00"):
    return [_e(photo_ts, prefix="img_1"), _e("2025-06-01T14:00:00", kind="video", prefix="img_1")]


@pytest.mark.parametrize("ranges", [[_rng("2025-06-01T09:00", "2025-06-01T10:30", 3600)], [_rng("2025-06-01T13:00", "2025-06-01T15:00", 3600)]])
def test_twin_video_follows_its_photo(ranges):
    photo, video = _pair()
    photo.path, video.path, video.timestamp_source = "/m/IMG_1.JPG", "/m/IMG_1.MOV", "creation_time"
    mv.apply_time_corrections([photo, video], {}, ranges)
    mv.validate_and_fix_spatiotemporal_coherency([photo, video])
    mv.settle_aligned_times([photo, video], {}, ranges)
    assert video.timestamp_source == "twin" and video.timestamp == photo.timestamp
    for rr in (ranges, [], ranges):  # render, periodo tolto, periodo rimesso
        mv.apply_time_corrections([photo, video], {}, rr)
        assert video.timestamp == photo.timestamp


@pytest.mark.parametrize("shown", ["2025-06-01T11:30:00", "2025-06-01T09:30:00", "2025-06-01T20:00:00"])
def test_reanchored_time_survives_recalculation(shown):
    r = [_rng("2025-06-01T09:00", "2025-06-01T10:00", 7200)]
    e = _e("2025-06-05T10:00:00")
    mv.apply_time_corrections([e], {}, r)
    e.align_dt(mv.iso_to_dt(shown), "reanchored")
    mv.settle_aligned_times([e], {}, r)
    mv.apply_time_corrections([e], {}, r)
    assert e.timestamp == shown


def test_kept_by_reanalyze_refresh_and_new_timeline(project, tmp_path):  # noqa: F811
    media, man = project
    d = _load(man)
    e = next(x for x in d["entries"] if x["rel_path"] == "IMG_1.jpg")
    orig = mv.iso_to_dt(e["timestamp"])
    day = e["timestamp"][:10]
    dev = mv.time_device_key(mv.TimelineEntry.from_dict(e))
    d["time_ranges"] = [_rng(day, day, 7200, dev)]
    man.write_text(json.dumps(d), encoding="utf-8")
    want = mv.dt_to_iso(orig + mv._dt.timedelta(hours=2))
    data = mv.load_manifest(man)
    assert mv.apply_time_corrections(data["entries"], {}, data["time_ranges"]) > 0
    d["entries"] = [x.to_dict() for x in data["entries"]]
    man.write_text(json.dumps(d), encoding="utf-8")
    assert mv.main(["--reanalyze-manifest", str(man), "--offline"]) == 0
    assert _by_name(man)["IMG_1.jpg"]["timestamp"] == want and _load(man)["time_ranges"] == d["time_ranges"]
    new = tmp_path / "nuovo.json"
    base = ["--media-dir", str(media), "-o", str(tmp_path / "v.mp4"), "--dry-run", "--offline", "--no-map", "--export-manifest", str(new)]
    assert mv.main(base + ["--new-timeline", str(man)]) == 0
    assert _by_name(new)["IMG_1.jpg"]["timestamp"] == want
    assert [dict(r) for r in _load(new)["time_ranges"]] == d["time_ranges"]
