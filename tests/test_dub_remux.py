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
    options.setdefault("keep_compatible_copies", False)  # covered by its own tests below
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


def test_remux_sing_along_subtitles_do_not_hide_full_dub_subtitles() -> None:
    reference = {
        "tracks": REFERENCE["tracks"]
        + [track(6, "subtitles", "fr", "French Sing-Along", "HDMV PGS")]
    }
    dubs = {"tracks": DUBS["tracks"] + [track(10, "subtitles", "fr", "Français", "SubRip/SRT")]}

    result = dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, reference, dubs)

    assert dub_decisions(result)[10] is True


def report_track(track_id: int, track_type: str, source_index: int, name: str, **fields) -> dict:
    data = {
        "id": track_id,
        "type": track_type,
        "source_index": source_index,
        "name": name,
        "original_name": fields.pop("original_name", name),
        "codec": "codec",
        "output_language": fields.pop("language", "en"),
        "default": False,
        "forced": False,
        "drop": False,
        "role": "normal",
        "role_reason": "",
        "duplicate_of_id": None,
        "duplicate_reason": "",
    }
    data.update(fields)
    return data


def test_preview_follows_the_organizer_dry_run() -> None:
    result = plan()
    report = {
        "status": "dry-run",
        "output": "/films/_sorted/remux.merged.mkv",
        "command": ["mkvmerge", "--track-order", "0:0,0:1,1:2,0:4,0:5,1:7"],
        "tracks": {
            "video": [report_track(0, "video", 0, "", original_name="Main video", default=True)],
            "audio": [
                report_track(1, "audio", 0, "English - TrueHD Atmos 7.1", default=True),
                report_track(2, "audio", 1, "Portuguese (Iberian) - E-AC-3 5.1", language="pt-PT"),
                report_track(4, "audio", 1, "Spanish", language="es-419", drop=True),
            ],
            "subtitles": [
                report_track(5, "subtitles", 0, "English (Forced)", forced=True, default=True, role="forced"),
                report_track(4, "subtitles", 0, "English"),
                report_track(7, "subtitles", 1, "Portuguese (Iberian)", language="pt-PT"),
                report_track(9, "subtitles", 1, "Portuguese (Iberian) (Forced)", drop=True, role="empty"),
                report_track(6, "subtitles", 0, "Sing-Along", role="singalong"),
            ],
        },
    }
    report["command"][-1] += ",0:6"

    preview = dub_remux.preview_from_report(result, report)

    kept = [(track.source_index, track.track_id) for track in preview.kept]
    assert kept == [(0, 0), (0, 1), (1, 2), (0, 4), (0, 5), (1, 7), (0, 6)]
    assert preview.kept[0].name == "Main video"
    assert preview.output_path == Path("/films/_sorted/remux.merged.mkv")
    forced = next(track for track in preview.tracks if track.key == (0, "subtitles", 5))
    assert forced.flags == ("Default", "Forced")
    assert next(track for track in preview.tracks if track.key == (0, "subtitles", 6)).flags == ("Sing-along",)
    dropped = {track.key: track.reason for track in preview.tracks if not track.include}
    assert dropped == {
        (1, "audio", 4): "the remux already has this language",
        (1, "subtitles", 9): "empty subtitle",
    }
    assert preview.tracks[-2:] == [track for track in preview.tracks if not track.include]
    lines = dub_remux.preview_lines(preview)
    assert any("left out: empty subtitle" in line for line in lines)


def test_preview_runs_the_organizer_as_a_dry_run_without_touching_the_callers_args(monkeypatch) -> None:
    seen = {}

    def fake_run(plan_arg, args, config_path, event_callback=None, cancel_callback=None):
        seen["dry_run"] = args.dry_run
        seen["report"] = args.report
        report = {"status": "dry-run", "output": "out.mkv", "command": [], "tracks": {}}
        return organizer.BatchRunResult([report], 0, [], None)

    monkeypatch.setattr(dub_remux, "run_dub_remux", fake_run)
    args, _config = dub_remux.default_organizer_args([])
    args.dry_run = False

    preview = dub_remux.preview_dub_remux(plan(), args, None)

    assert seen == {"dry_run": True, "report": False}
    assert args.dry_run is False
    assert preview.tracks == []


def test_preview_reports_organizer_errors(monkeypatch) -> None:
    def fake_run(*_args, **_kwargs):
        return organizer.BatchRunResult([{"status": "error", "message": "boom"}], 1, [], None)

    monkeypatch.setattr(dub_remux, "run_dub_remux", fake_run)
    args, _config = dub_remux.default_organizer_args([])

    try:
        dub_remux.preview_dub_remux(plan(), args, None)
    except dub_remux.DubRemuxError as error:
        assert "boom" in str(error)
    else:
        raise AssertionError("expected DubRemuxError")


def test_plan_reads_a_bare_portuguese_dub_as_european_when_brazilian_is_tagged() -> None:
    reference = {"tracks": REFERENCE["tracks"] + [track(6, "audio", "pt-PT", "Português", "AC-3")]}
    dubs = {
        "tracks": [
            track(0, "video", codec="AVC"),
            track(1, "audio", "pt", "Portuguese"),
            track(2, "audio", "pt-BR", "Português (Brasil)"),
        ]
    }

    result = dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, reference, dubs)

    decisions = {decision.track_id: decision for decision in result.decisions if decision.source_index == dub_remux.DUB_SOURCE}
    assert decisions[1].language == "pt-PT"
    assert decisions[1].include is False
    assert decisions[2].include is True


def test_plan_keeps_one_compatible_english_copy_when_the_remux_has_only_lossless_audio() -> None:
    reference = {
        "tracks": [
            track(0, "video", codec="AVC"),
            track(1, "audio", "en", "DTS-HD MA 5.1", "DTS-HD Master Audio", default_track=True, audio_channels=6),
            track(2, "audio", "en", "Commentary", "AC-3", audio_channels=2),
        ]
    }
    dubs = {
        "tracks": [
            track(0, "video", codec="AVC"),
            track(1, "audio", "en", "English", "AAC", audio_channels=2),
            track(2, "audio", "en", "English", "E-AC-3", audio_channels=6),
            track(3, "audio", "en", "English Audio Description", "E-AC-3", flag_visual_impaired=True, audio_channels=6),
            track(4, "audio", "pt", "Portuguese", "E-AC-3", audio_channels=6),
        ]
    }

    result = dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, reference, dubs)
    decisions = {d.track_id: d for d in result.decisions if d.source_index == dub_remux.DUB_SOURCE}

    assert decisions[2].include is True
    assert decisions[2].reason == "compatible copy; the remux has only DTS-HD MA"
    assert decisions[1].include is False
    assert decisions[3].include is False
    assert decisions[4].include is True
    assert "1:2:" in result.audio_delays

    without = dub_remux.plan_dub_remux(
        Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, reference, dubs, keep_compatible_copies=False
    )
    assert {d.track_id: d.include for d in without.decisions if d.source_index == dub_remux.DUB_SOURCE}[2] is False


def test_plan_adds_no_copy_when_the_remux_already_has_a_compatible_track() -> None:
    reference = {
        "tracks": REFERENCE["tracks"] + [track(7, "audio", "en", "English Dolby Digital 5.1", "AC-3", audio_channels=6)]
    }

    result = dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, reference, DUBS)

    assert dub_decisions(result)[1] is False
    assert dub_decisions(dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, REFERENCE, DUBS))[1]
