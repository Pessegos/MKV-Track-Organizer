from __future__ import annotations

import os
from fractions import Fraction
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import dub_remux
import dub_sync
import dub_sync_page as page_module
from test_dub_remux import CORRECTION, DUBS, REFERENCE


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def media(path: str, fps: Fraction | None, audio_languages: list[str], subtitles: int = 0) -> dub_sync.MediaInfo:
    streams = tuple(
        dub_sync.StreamInfo(index + 1, index, "eac3", language, "", 6) for index, language in enumerate(audio_languages)
    )
    return dub_sync.MediaInfo(Path(path), 7200.0, 0.0, fps, streams, subtitles)


def make_result(confidence: str = "high") -> dub_sync.DubSyncResult:
    reference = media("remux.mkv", Fraction(24000, 1001), ["eng"], 3)
    source = media("dubs.mkv", None, ["eng", "por"], 2)
    pair = dub_sync.choose_stream_pair(reference.audio, source.audio)
    ratio = dub_sync.SpeedRatio(Fraction(1000, 1001), "23.976", "24.000")
    model = dub_sync.SyncModel(0.8, float(ratio.value), 0.999001, 1e-7, ratio)
    probes = tuple(
        dub_sync.SyncProbe(t, model.source_time(t), 0.9, 0.3, True, "match", 0.0001)
        for t in range(200, 7000, 400)
    )
    return dub_sync.DubSyncResult(
        reference=reference,
        source=source,
        pair=pair,
        probes=probes,
        model=model,
        correction=dub_sync.correction_from_model(model),
        confidence=confidence,
        confidence_score=97 if confidence == "high" else 30,
        matched_probes=len(probes),
        covered_probes=len(probes),
        residual_p95_ms=0.4,
        residual_max_ms=0.6,
        zones=(dub_sync.MismatchZone("offset-change", 6900.0, 7100.0, 1, 2500.0, "end"),),
        warnings=("Example warning",) if confidence != "high" else (),
    )


def make_plan() -> dub_remux.DubRemuxPlan:
    return dub_remux.plan_dub_remux(Path("remux.mkv"), Path("dubs.mkv"), CORRECTION, REFERENCE, DUBS)


def make_page() -> page_module.DubSyncPage:
    services = page_module.PageServices(organizer_args=lambda: (None, None))
    return page_module.DubSyncPage(services)


def test_formatting_helpers() -> None:
    result = make_result()

    assert page_module.format_duration(7265) == "2h01m"
    assert page_module.format_duration(None) == "unknown length"
    assert page_module.format_clock(3725.4) == "1:02:05"
    assert page_module.describe_offset(result) == "Dubs 800 ms late"
    assert page_module.describe_speed(result) == "24.000 → 23.976 fps"
    assert "of" in page_module.describe_agreement(result)
    described = page_module.describe_media(result.reference)
    assert "23.976 fps video" in described and "2h00m" in described and "3 subtitles" in described
    assert page_module.describe_media(result.source).startswith("no video")


def test_default_output_path_matches_the_organizer_merge_name(tmp_path: Path) -> None:
    path = page_module.default_output_path(tmp_path / "Movie.mkv", tmp_path / "Dubs.mkv")

    assert path == tmp_path / "_sorted" / "Movie.merged.mkv"
    custom = page_module.default_output_path(tmp_path / "Movie.mkv", tmp_path / "Dubs.mkv", tmp_path / "out")
    assert custom.parent == tmp_path / "out"


def test_page_starts_with_actions_disabled(qapp) -> None:
    page = make_page()

    assert not page.analyze_button.isEnabled()
    assert not page.create_button.isEnabled()
    assert page.verdict.text() == "Not checked yet"


def test_page_shows_result_and_track_plan(qapp) -> None:
    page = make_page()

    page.show_result(make_result(), make_plan())

    assert page.verdict.text().startswith("Reliable")
    assert page.verdict.objectName() == "verdictHigh"
    assert page.speed_value.text() == "24.000 → 23.976 fps"
    assert "--sync" in page.details.text()
    assert "different or dubbed credits" in page.details.text()
    assert page.create_button.isEnabled()
    froms = [page.tracks_table.item(row, 1).text() for row in range(page.tracks_table.rowCount())]
    types = [page.tracks_table.item(row, 2).text() for row in range(page.tracks_table.rowCount())]
    assert types[0] == "Video" and froms[0] == "Remux"
    assert types.index("Subtitle") > max(index for index, kind in enumerate(types) if kind == "Audio")
    assert "Dubs" in froms


def test_unticking_a_dub_track_updates_the_plan(qapp) -> None:
    page = make_page()
    plan = make_plan()
    page.show_result(make_result(), plan)
    row = next(
        row
        for row in range(page.tracks_table.rowCount())
        if page.tracks_table.item(row, 0).data(Qt.UserRole) == (dub_remux.DUB_SOURCE, "audio", 2)
    )

    page.tracks_table.item(row, 0).setCheckState(Qt.Unchecked)

    assert plan.selection_overrides["1:audio:2"] is False
    assert "1:2:" not in plan.audio_delays


def test_low_confidence_result_is_flagged(qapp) -> None:
    page = make_page()

    page.show_result(make_result("low"), make_plan())

    assert page.verdict.objectName() == "verdictLow"
    assert "uncertain" in page.status_label.text()
    assert "Example warning" in page.details.text()


def test_main_window_opens_on_sync_dubs(qapp, tmp_path, monkeypatch) -> None:
    import mkv_track_organizer as organizer
    import mkv_track_organizer_gui as gui

    monkeypatch.setattr(gui, "gui_profile_store_path", lambda: tmp_path / "profiles.json")
    monkeypatch.setattr(organizer, "DEFAULT_CONFIG_PATH", tmp_path / "config.json")
    window = gui.MainWindow()

    assert window.tabs.currentWidget() is window.dub_sync_page
    assert [window.tabs.tabText(index) for index in range(window.tabs.count())] == [
        "Sync dubs",
        "Organizer",
        "MakeMKV Batch",
        "Manual sync",
        "Settings",
    ]
    window.close()
