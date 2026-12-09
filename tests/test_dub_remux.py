from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import dub_remux
import dub_sync
import mkv_track_organizer as organizer


def track(track_id: int, track_type: str, language: str = "und", name: str = "", codec: str = "E-AC-3", **flags) -> dict:
    properties = {"language_ietf": language, "track_name": name, "codec_id": "A_EAC3"}
    properties.update(flags)
    return {"id": track_id, "type": track_type, "codec": codec, "properties": properties}


REFERENCE = {
    "tracks": [
        track(0, "video", codec="HEVC"),
        track(1, "audio", "en", "English Atmos", "TrueHD Atmos", default_track=True),
        track(2, "audio", "en", "Commentary with the directors", "AC-3"),
        track(3, "audio", "es-419", "Spanish (Latin America)", "AC-3"),
        track(4, "subtitles", "en", "English", "HDMV PGS"),
        track(5, "subtitles", "en", "English Forced", "HDMV PGS", forced_track=True),
    ]
}

DUBS = {
    "tracks": [
        track(0, "video", codec="AVC"),
        track(1, "audio", "en", "English"),
        track(2, "audio", "pt-PT", "Português"),
        track(3, "audio", "pt-BR", "Português (Brasil)"),
        track(4, "audio", "es-419", "Español (Latinoamérica)"),
        track(5, "audio", "es-ES", "Español (España)"),
        track(6, "audio", "en", "English Audio Description", flag_visual_impaired=True),
        track(7, "subtitles", "pt-PT", "Português", "SubRip/SRT"),
        track(8, "subtitles", "en", "English", "SubRip/SRT"),
        track(9, "subtitles", "pt-PT", "Português [Forced]", "SubRip/SRT", forced_track=True),
    ]
}

CORRECTION = dub_sync.SyncCorrection(-801, Fraction(1001, 1000))


def plan(**options) -> dub_remux.DubRemuxPlan:
    return dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, REFERENCE, DUBS, **options)


def dub_decisions(result: dub_remux.DubRemuxPlan) -> dict[int, bool]:
    return {
        decision.track_id: decision.include
        for decision in result.decisions
        if decision.source_index == dub_remux.DUB_SOURCE
    }


def test_plan_keeps_new_dub_languages_and_drops_what_the_remux_already_has() -> None:
    decisions = dub_decisions(plan())

    assert decisions == {
        0: False,  # dub video: the remux supplies video
        1: False,  # English: original language already in the remux
        2: True,
        3: True,
        4: False,  # es-419 already in the remux
        5: True,
        6: False,  # audio description
        7: True,
        8: False,  # English full subtitles already in the remux
        9: True,  # Portuguese forced subtitles are new
    }


def test_plan_delays_only_kept_dub_tracks_with_file_specific_ids() -> None:
    result = plan()

    assert result.audio_delays == "1:2:-801,1001/1000, 1:3:-801,1001/1000, 1:5:-801,1001/1000"
    assert result.subtitle_delays == "1:7:-801,1001/1000, 1:9:-801,1001/1000"
    parsed = organizer.parse_track_delay_overrides(result.audio_delays, "--audio-delays")
    assert parsed[(1, 2)].delay_ms == -801
    assert parsed[(1, 2)].stretch_factor == 1.001


def test_plan_only_forces_exclusions_and_manual_changes() -> None:
    result = plan()
    overrides = result.selection_overrides

    assert overrides["1:audio:1"] is False
    assert overrides["1:audio:6"] is False
    assert "1:audio:2" not in overrides
    assert not any(key.startswith("0:") for key in overrides)

    result.set_included(dub_remux.DUB_SOURCE, "audio", 1, True)
    assert result.selection_overrides["1:audio:1"] is True
    assert "1:1:-801,1001/1000" in result.audio_delays


def test_plan_options_keep_duplicates_and_description() -> None:
    decisions = dub_decisions(plan(keep_duplicate_languages=True, keep_audio_description=True))

    assert decisions[1] and decisions[4] and decisions[6] and decisions[8]
    assert decisions[0] is False


def test_apply_plan_to_args_sets_up_a_merge(tmp_path: Path) -> None:
    args, _config = dub_remux.default_organizer_args()
    result = plan()

    dub_remux.apply_plan_to_args(args, result)

    assert args.merge_inputs is True
    assert args.input_paths == [Path("remux.mkv"), Path("dubs.mkv")]
    assert args.audio_delays == result.audio_delays
    assert args.track_selection_overrides == result.selection_overrides
