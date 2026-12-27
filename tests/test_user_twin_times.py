# -*- coding: utf-8 -*-
"""L'orario di un video allineato alla foto gemella deve restare quello allineato fino al video finale."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import montaggio_vacanze as mv  # noqa: E402

RAW, RIGHT = "2025-06-01T14:00:00", "2025-06-01T10:00:00"


def _pair():
    kw = dict(prefix="img_1", device="Apple iPhone 13")
    return (mv.TimelineEntry(id="p", kind="photo", path="/m/IMG_1.HEIC", timestamp=RIGHT, timestamp_source="exif", **kw),
            mv.TimelineEntry(id="v", kind="video", path="/m/IMG_1.MOV", timestamp=RAW, timestamp_source="creation_time", **kw))


def _saved(tmp_path, entries, offsets):
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"entries": [e.to_dict() for e in entries], "time_offsets": offsets}), encoding="utf-8")
    return p


@pytest.mark.parametrize("offsets,final", [({}, RIGHT), ({"Apple iPhone 13": 3600}, "2025-06-01T11:00:00")])
def test_aligned_time_survives_recalculation(tmp_path, offsets, final):
    photo, video = _pair()
    mv.apply_time_corrections([photo, video], offsets)
    mv.validate_and_fix_spatiotemporal_coherency([photo, video])
    assert video.timestamp_source == "twin" and video.timestamp == final
    man = mv.load_manifest(_saved(tmp_path, [photo, video], offsets))
    mv.apply_time_corrections(man["entries"], man["time_offsets"])  # come fa il render
    assert [e.timestamp for e in man["entries"]] == [final, final]
    mv.apply_time_corrections(man["entries"], {"Apple iPhone 13": 7200})  # nuova correzione: si spostano insieme
    assert [e.timestamp for e in man["entries"]] == ["2025-06-01T12:00:00"] * 2


@pytest.mark.parametrize("offset,final", [(0, RIGHT), (3600, "2025-06-01T11:00:00")])
def test_projects_already_saved_are_repaired(tmp_path, offset, final):
    _, video = _pair()
    video.timestamp, video.timestamp_orig, video.timestamp_source = final, RAW, "twin"
    offsets = {"Apple iPhone 13": offset}
    man = mv.load_manifest(_saved(tmp_path, [video], offsets))
    mv.apply_time_corrections(man["entries"], offsets)
    assert man["entries"][0].timestamp == final


def test_manual_time_still_wins(tmp_path):
    _, video = _pair()
    video.timestamp = video.timestamp_manual = "2025-06-02T09:00:00"
    video.timestamp_orig, video.timestamp_source = RAW, "twin"
    man = mv.load_manifest(_saved(tmp_path, [video], {}))
    mv.apply_time_corrections(man["entries"], {})
    assert (man["entries"][0].timestamp, man["entries"][0].timestamp_orig) == ("2025-06-02T09:00:00", RAW)
