from __future__ import annotations

import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

import dub_sync as ds


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def stream(
    relative_index: int,
    language: str,
    channels: int = 6,
    title: str = "",
    default: bool = False,
    visual_impaired: bool = False,
) -> ds.StreamInfo:
    return ds.StreamInfo(
        index=relative_index + 1,
        relative_index=relative_index,
        codec="eac3",
        language=language,
        title=title,
        channels=channels,
        default=default,
        visual_impaired=visual_impaired,
    )


def probe(reference: float, offset: float, score: float = 0.9, uniqueness: float = 0.3) -> ds.SyncProbe:
    return ds.SyncProbe(reference, reference + offset, score, uniqueness)


def test_known_ratios_cover_ntsc_film_and_pal_speedups() -> None:
    ratios = {ratio.value: ratio for ratio in ds.known_speed_ratios()}

    ntsc_vs_film = ratios[Fraction(1000, 1001)]
    assert ntsc_vs_film.reference_fps == "23.976"
    assert ntsc_vs_film.source_fps == "24.000"
    assert ntsc_vs_film.stretch == Fraction(1001, 1000)
    assert Fraction(1001, 960) in {ratio.stretch for ratio in ratios.values()}
    assert ratios[Fraction(1)].is_identity


def test_speed_ratio_from_container_frame_rates() -> None:
    hint = ds.speed_ratio_from_fps(Fraction(24000, 1001), Fraction(24))

    assert hint is not None
    assert hint.value == Fraction(1000, 1001)
    assert ds.speed_ratio_from_fps(Fraction(24000, 1001), Fraction(24000, 1001)).is_identity
    assert ds.speed_ratio_from_fps(Fraction(30000, 1001), Fraction(24)) is None
    assert ds.speed_ratio_from_fps(None, Fraction(24)) is None


def test_correction_maps_source_timestamps_back_to_reference() -> None:
    model = ds.SyncModel(
        intercept_seconds=-0.5,
        ratio=float(Fraction(1000, 1001)),
        measured_ratio=0.999001,
        ratio_standard_error=1e-7,
        snapped=ds.SpeedRatio(Fraction(1000, 1001), "23.976", "24.000"),
    )

    correction = ds.correction_from_model(model)

    assert correction.stretch == Fraction(1001, 1000)
    assert correction.mkvmerge_value == "+500,1001/1000"
    # mkvmerge applies ts * stretch + delay: a source event at a + b*t lands on t.
    for reference_time in (0.0, 600.0, 6000.0):
        source_time = model.source_time(reference_time)
        corrected = source_time * float(correction.stretch) + correction.delay_ms / 1000.0
        assert corrected == pytest.approx(reference_time, abs=0.001)


def test_correction_without_speed_change_is_a_plain_delay() -> None:
    model = ds.SyncModel(1.234, 1.0, 1.0000004, 1e-7, ds.SpeedRatio(Fraction(1)))

    correction = ds.correction_from_model(model)

    assert not correction.has_stretch
    assert correction.mkvmerge_value == "-1234"


def test_fit_snaps_to_exact_frame_rate_ratio_and_ignores_outliers() -> None:
    rng = np.random.default_rng(3)
    ratio = 1000 / 1001
    probes = []
    for reference in np.linspace(120, 6600, 36):
        source = -0.75 + ratio * reference + rng.normal(0, 0.002)
        probes.append(ds.SyncProbe(float(reference), float(source), 0.9, 0.3))
    probes[5] = ds.SyncProbe(probes[5].reference_seconds, probes[5].source_seconds + 0.4, 0.9, 0.3)
    probes[30] = ds.SyncProbe(probes[30].reference_seconds, probes[30].source_seconds - 2.0, 0.8, 0.2)

    fitted = ds.fit_sync_model(probes)

    assert fitted is not None
    model, inliers = fitted
    assert model.snapped is not None
    assert model.snapped.value == Fraction(1000, 1001)
    assert model.intercept_seconds == pytest.approx(-0.75, abs=0.002)
    assert not inliers[5] and not inliers[30]
    assert inliers.sum() == 34


def test_fit_keeps_non_standard_drift_when_no_ratio_matches() -> None:
    probes = [probe(reference, 0.2 + 0.0004 * reference) for reference in np.linspace(100, 5000, 20)]

    model, _inliers = ds.fit_sync_model(probes)

    assert model.snapped is None
    assert model.ratio == pytest.approx(1.0004, abs=1e-6)
    assert ds.correction_from_model(model).has_stretch


def test_fit_needs_two_strong_probes() -> None:
    assert ds.fit_sync_model([probe(100, 1.0), probe(200, 1.0, score=0.1)]) is None


def fitted_probes(offsets: list[float], weak: set[int] = frozenset()) -> tuple[list[ds.SyncProbe], ds.SyncModel]:
    probes = [
        probe(100.0 + index * 100.0, offset, score=0.2 if index in weak else 0.9)
        for index, offset in enumerate(offsets)
    ]
    model, inliers = ds.fit_sync_model(probes)
    return ds.classify_probes(probes, model, inliers), model


def classified(offsets: list[float], weak: set[int] = frozenset()) -> list[ds.SyncProbe]:
    return fitted_probes(offsets, weak)[0]


def test_zones_flag_end_credits_isolated_points_and_persistent_shifts() -> None:
    duration = 2100.0
    credits = classified([1.0] * 18 + [1.0, 3.5, 3.5])
    zones = ds.find_mismatch_zones(credits, duration, 20.0)
    assert [(zone.kind, zone.position, zone.persistent) for zone in zones] == [("offset-change", "end", False)]
    assert zones[0].offset_change_ms == pytest.approx(2500.0)

    isolated = classified([1.0] * 9 + [1.3] + [1.0] * 10)
    zones = ds.find_mismatch_zones(isolated, duration, 20.0)
    assert [zone.kind for zone in zones] == ["isolated"]

    shifted = classified([1.0] * 12 + [4.0] * 8)
    zones = ds.find_mismatch_zones(shifted, duration, 20.0)
    assert len(zones) == 1 and zones[0].persistent
    assert zones[0].offset_change_ms == pytest.approx(3000.0)

    silence = classified([1.0] * 20, weak={6, 7, 8})
    zones = ds.find_mismatch_zones(silence, duration, 20.0)
    assert [zone.kind for zone in zones] == ["unclear"]


def test_confidence_levels() -> None:
    good, model = fitted_probes([1.0] * 20)
    level, score, p95, _worst, warnings = ds.judge_confidence(good, model, ds.find_mismatch_zones(good, 2100, 20))
    assert level == "high" and score == 100 and p95 < 1.0 and not warnings

    shifted, model = fitted_probes([1.0] * 12 + [4.0] * 8)
    zones = ds.find_mismatch_zones(shifted, 2100, 20)
    level, _score, _p95, _worst, warnings = ds.judge_confidence(shifted, model, zones)
    assert level == "low"
    assert any("different offset" in warning for warning in warnings)


def test_stream_pair_prefers_english_and_avoids_description_tracks() -> None:
    reference = [stream(0, "eng", 8, default=True), stream(1, "eng", 2, "Commentary")]
    source = [
        stream(0, "por"),
        stream(1, "eng", title="English Audio Description", visual_impaired=True),
        stream(2, "eng"),
        stream(3, "spa"),
    ]

    pair = ds.choose_stream_pair(reference, source)

    assert pair.reference.relative_index == 0
    assert pair.source.relative_index == 2
    assert pair.same_language
    assert pair.channel_mode == "mix"


def test_stream_pair_without_shared_language_compares_front_channels() -> None:
    pair = ds.choose_stream_pair([stream(0, "eng", 8)], [stream(0, "por"), stream(1, "spa", 2)])

    assert not pair.same_language
    assert pair.source.relative_index == 0
    assert pair.channel_mode == "front"


def test_stream_pair_honours_forced_streams() -> None:
    pair = ds.choose_stream_pair([stream(0, "eng")], [stream(0, "eng"), stream(1, "por")], source_stream=1)

    assert pair.source.relative_index == 1
    with pytest.raises(ds.DubSyncError):
        ds.choose_stream_pair([stream(0, "eng")], [stream(0, "eng")], source_stream=4)


def test_parse_probe_payload_reads_frame_rate_start_and_dispositions() -> None:
    payload = {
        "format": {"duration": "6012.5", "start_time": "-0.005"},
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "avg_frame_rate": "24000/1001"},
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "eac3",
                "channels": 6,
                "tags": {"language": "por", "title": "Portuguese"},
                "disposition": {"default": 1, "comment": 0, "visual_impaired": 0},
            },
            {
                "index": 2,
                "codec_type": "audio",
                "codec_name": "eac3",
                "channels": 2,
                "tags": {"language": "eng"},
                "disposition": {"default": 0, "comment": 0, "visual_impaired": 1},
            },
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"},
        ],
    }

    media = ds.parse_probe_payload(Path("dubs.mkv"), payload)

    assert media.duration_seconds == pytest.approx(6012.5)
    assert media.start_seconds == pytest.approx(-0.005)
    assert media.video_fps == Fraction(24000, 1001)
    assert [audio.relative_index for audio in media.audio] == [0, 1]
    assert media.audio[0].default and not media.audio[0].is_secondary
    assert media.audio[1].is_secondary
    assert media.subtitle_count == 1


def test_normalized_cross_correlation_finds_shifted_template() -> None:
    rng = np.random.default_rng(1)
    signal = rng.standard_normal(5000)
    template = signal[1234:2234] * 3.0 + 7.0

    ncc = ds.normalized_cross_correlation(template, signal)
    lag, peak, uniqueness = ds.correlation_peak(ncc, exclusion=50)

    assert round(lag) == 1234
    assert peak == pytest.approx(1.0, abs=1e-6)
    assert uniqueness > 0.5


# ---------------------------------------------------------------------------
# End-to-end with synthetic audio
# ---------------------------------------------------------------------------

RATE = 8000
needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg is required for decoding"
)


def synthetic_soundtrack(rng: np.random.Generator, seconds: float) -> np.ndarray:
    samples = int(seconds * RATE)
    out = np.zeros(samples)
    time = 0.0
    while time < seconds:
        length_seconds = rng.uniform(0.2, 3.5)
        start = int(time * RATE)
        end = min(samples, int((time + length_seconds) * RATE))
        if end > start:
            length = end - start
            if rng.random() < 0.5:
                burst = rng.standard_normal(length)
            else:
                t = np.arange(length) / RATE
                burst = np.sin(2 * np.pi * rng.uniform(90, 1400) * t)
            decay = np.exp(-np.arange(length) / RATE / rng.uniform(0.3, 4.0))
            out[start:end] += burst * decay * rng.uniform(0.05, 0.6)
        time += length_seconds + rng.uniform(0.0, 1.2)
    return out


def warp(signal: np.ndarray, intercept: float, ratio: float, seconds: float) -> np.ndarray:
    times = np.arange(int(seconds * RATE)) / RATE
    reference_times = (times - intercept) / ratio
    valid = (reference_times >= 0) & (reference_times <= (signal.size - 1) / RATE)
    out = np.zeros(times.size)
    out[valid] = np.interp(reference_times[valid] * RATE, np.arange(signal.size), signal)
    return out


def write_audio(path: Path, signal: np.ndarray, language: str, codec: str) -> None:
    data = np.stack([signal, signal], axis=1).astype(np.float32)
    command = ["ffmpeg", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "-"]
    if codec == "ac3":
        command += ["-ar", "48000", "-c:a", "ac3", "-b:a", "192k"]
    else:
        command += ["-c:a", codec]
    command += ["-metadata:s:a:0", f"language={language}", str(path)]
    subprocess.run(command, input=data.tobytes(), check=True)


@needs_ffmpeg
@pytest.mark.parametrize(
    ("intercept", "ratio", "expected_delay", "expected_stretch"),
    [
        (1.234, 1.0, -1234, None),
        (-0.5, 1000 / 1001, 501, Fraction(1001, 1000)),
    ],
)
def test_analyze_synthetic_dub_source(
    tmp_path: Path,
    intercept: float,
    ratio: float,
    expected_delay: int,
    expected_stretch: Fraction | None,
) -> None:
    rng = np.random.default_rng(5)
    seconds = 300.0
    soundtrack = synthetic_soundtrack(rng, seconds)
    reference_path = tmp_path / "remux.mka"
    source_path = tmp_path / "dubs.mka"
    write_audio(reference_path, soundtrack, "eng", "flac")
    write_audio(source_path, warp(soundtrack, intercept, ratio, seconds * ratio + intercept + 2), "eng", "ac3")

    result = ds.analyze(ds.DubSyncSettings(reference_path, source_path, probe_count=12, coarse_probe_count=4))

    assert result.correction is not None
    assert abs(result.correction.delay_ms - expected_delay) <= 3
    if expected_stretch is None:
        assert not result.correction.has_stretch
    else:
        assert result.correction.stretch == expected_stretch
    assert result.confidence == "high"
    assert result.usable
    assert result.matched_probes >= 10
