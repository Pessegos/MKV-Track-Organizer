"""Automatic dub synchronization.

Measure how a separate dub source (for example a streaming release that only
contributes extra languages) lines up with a reference remux, and turn the
result into one mkvmerge ``--sync delay,stretch`` correction.

The timing model is linear: content heard at reference time ``t`` is heard in
the source at ``intercept + ratio * t``. A ratio different from 1 means the two
releases run at different speeds, typically 23.976 fps against 24.000 fps or a
25 fps PAL speed-up. Known frame-rate ratios are recognised exactly so the
stretch does not accumulate rounding drift over a feature-length film.

The analysis works in two passes:

1. Coarse: a few long reference windows are searched for in wide source
   windows to find the rough offset and speed.
2. Fine: many short reference windows spread across the film are located near
   the predicted position, first on a loudness envelope and then refined on the
   waveform. A robust line fit rejects windows that do not belong to the main
   timing (different logos, dubbed credits, edited scenes) and reports them as
   mismatch zones instead of letting them skew the correction.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

import audio_sync as core


ANALYSIS_SAMPLE_RATE = 8_000
ENVELOPE_FRAME_SECONDS = 0.020
ENVELOPE_HOP_SECONDS = 0.005

MIN_MATCH_SCORE = 0.45
MIN_MATCH_UNIQUENESS = 0.06
INLIER_TOLERANCE_SECONDS = 0.025
COARSE_TOLERANCE_SECONDS = 0.200

FRAME_RATES: tuple[tuple[str, Fraction], ...] = (
    ("23.976", Fraction(24000, 1001)),
    ("24.000", Fraction(24, 1)),
    ("25.000", Fraction(25, 1)),
)

COMMENTARY_WORDS = ("commentary", "comentario", "comentário", "commentaire", "kommentar")
DESCRIPTION_WORDS = (
    "description",
    "descriptive",
    "described",
    "audiodescri",
    "audio descri",
    "audiodeskri",
    "descripción",
    "descripcion",
    "visually impaired",
)


class DubSyncError(core.AudioSyncError):
    """Raised when the dub sync analysis cannot produce a usable answer."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpeedRatio:
    """Source seconds per reference second, with the frame rates it implies."""

    value: Fraction
    reference_fps: str = ""
    source_fps: str = ""

    @property
    def is_identity(self) -> bool:
        return self.value == 1

    @property
    def stretch(self) -> Fraction:
        """mkvmerge stretch factor to apply to the source tracks."""
        return 1 / self.value

    @property
    def label(self) -> str:
        if self.is_identity:
            return "same speed"
        return f"source {self.source_fps} fps vs reference {self.reference_fps} fps"


@dataclass(frozen=True)
class StreamInfo:
    index: int
    relative_index: int
    codec: str
    language: str = ""
    title: str = ""
    channels: int | None = None
    default: bool = False
    commentary: bool = False
    visual_impaired: bool = False

    @property
    def label(self) -> str:
        parts = [f"audio {self.relative_index}", self.codec]
        if self.language:
            parts.append(self.language)
        if self.channels:
            parts.append(f"{self.channels}ch")
        if self.title:
            parts.append(self.title)
        return " | ".join(parts)

    @property
    def is_secondary(self) -> bool:
        """Commentary or audio description: poor material for sync analysis."""
        text = self.title.casefold()
        return (
            self.commentary
            or self.visual_impaired
            or any(word in text for word in COMMENTARY_WORDS)
            or any(word in text for word in DESCRIPTION_WORDS)
        )


@dataclass(frozen=True)
class MediaInfo:
    path: Path
    duration_seconds: float | None
    start_seconds: float
    video_fps: Fraction | None
    audio: tuple[StreamInfo, ...]
    subtitle_count: int = 0


@dataclass(frozen=True)
class StreamPair:
    reference: StreamInfo
    source: StreamInfo
    same_language: bool
    channel_mode: str
    reason: str


@dataclass(frozen=True)
class SyncProbe:
    reference_seconds: float
    source_seconds: float
    score: float
    uniqueness: float
    refined: bool = False
    status: str = "pending"
    residual_seconds: float = 0.0

    @property
    def offset_seconds(self) -> float:
        return self.source_seconds - self.reference_seconds

    @property
    def is_strong(self) -> bool:
        return self.score >= MIN_MATCH_SCORE and self.uniqueness >= MIN_MATCH_UNIQUENESS


@dataclass(frozen=True)
class SyncModel:
    intercept_seconds: float
    ratio: float
    measured_ratio: float
    ratio_standard_error: float
    snapped: SpeedRatio | None = None

    def source_time(self, reference_seconds: float) -> float:
        return self.intercept_seconds + self.ratio * reference_seconds


@dataclass(frozen=True)
class SyncCorrection:
    """mkvmerge correction for the source tracks: ``ts * stretch + delay``."""

    delay_ms: int
    stretch: Fraction | float | None = None

    @property
    def has_stretch(self) -> bool:
        return self.stretch is not None and abs(float(self.stretch) - 1.0) > 1e-12

    @property
    def mkvmerge_value(self) -> str:
        if not self.has_stretch:
            return f"{self.delay_ms:+d}"
        return f"{self.delay_ms:+d},{format_stretch(self.stretch)}"


@dataclass(frozen=True)
class MismatchZone:
    kind: str
    start_seconds: float
    end_seconds: float
    probes: int
    offset_change_ms: float | None = None
    position: str = "middle"
    persistent: bool = False

    @property
    def description(self) -> str:
        span = f"{core.format_time(self.start_seconds)}-{core.format_time(self.end_seconds)}"
        where = {"start": " near the start", "end": " near the end"}.get(self.position, "")
        if self.kind == "offset-change" and self.offset_change_ms is not None and self.persistent:
            return (
                f"from {core.format_time(self.start_seconds)} onwards the timing shifts by "
                f"{self.offset_change_ms:+.0f} ms (scene added or removed around there?)"
            )
        if self.kind == "offset-change" and self.offset_change_ms is not None:
            hint = {
                "start": " (different opening or logos?)",
                "end": " (different or dubbed credits?)",
            }.get(self.position, " (different edit or inserted/cut scene?)")
            return (
                f"{span}{where}: timing differs by {self.offset_change_ms:+.0f} ms "
                f"from the rest of the film{hint}"
            )
        if self.kind == "isolated" and self.offset_change_ms is not None:
            return f"{span}: one sampled point disagreed by {self.offset_change_ms:+.0f} ms and was ignored"
        return f"{span}{where}: no clear match (silence, different music or different content)"


@dataclass(frozen=True)
class DubSyncSettings:
    reference_path: Path
    source_path: Path
    reference_stream: int | None = None
    source_stream: int | None = None
    channel_mode: str = "auto"
    probe_count: int = 36
    probe_window_seconds: float = 20.0
    coarse_probe_count: int = 5
    coarse_window_seconds: float = 30.0
    coarse_search_seconds: float = 45.0
    fine_margin_seconds: float = 4.0
    ffmpeg_path: Path | None = None
    ffprobe_path: Path | None = None


@dataclass(frozen=True)
class DubSyncResult:
    reference: MediaInfo
    source: MediaInfo
    pair: StreamPair
    probes: tuple[SyncProbe, ...]
    model: SyncModel | None
    correction: SyncCorrection | None
    confidence: str
    confidence_score: int
    matched_probes: int
    covered_probes: int
    residual_p95_ms: float
    residual_max_ms: float
    zones: tuple[MismatchZone, ...] = ()
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    fps_hint: SpeedRatio | None = None

    @property
    def usable(self) -> bool:
        return self.correction is not None and self.confidence in {"high", "medium"}


# ---------------------------------------------------------------------------
# Speed ratios
# ---------------------------------------------------------------------------


def known_speed_ratios() -> list[SpeedRatio]:
    ratios = [SpeedRatio(Fraction(1))]
    for reference_label, reference_fps in FRAME_RATES:
        for source_label, source_fps in FRAME_RATES:
            if reference_fps == source_fps:
                continue
            ratios.append(SpeedRatio(reference_fps / source_fps, reference_label, source_label))
    return ratios


def speed_ratio_from_fps(reference_fps: Fraction | None, source_fps: Fraction | None) -> SpeedRatio | None:
    """Expected speed ratio from container frame rates, when both are standard."""
    if not reference_fps or not source_fps:
        return None
    reference_label = nearest_frame_rate_label(reference_fps)
    source_label = nearest_frame_rate_label(source_fps)
    if not reference_label or not source_label:
        return None
    rates = dict(FRAME_RATES)
    value = rates[reference_label] / rates[source_label]
    if value == 1:
        return SpeedRatio(Fraction(1))
    return SpeedRatio(value, reference_label, source_label)


def nearest_frame_rate_label(fps: Fraction) -> str:
    for label, value in FRAME_RATES:
        if abs(float(fps) - float(value)) <= 0.0015:
            return label
    return ""


def format_stretch(value: Fraction | float) -> str:
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    text = f"{float(value):.9f}".rstrip("0").rstrip(".")
    return text if "." in text else f"{text}.0"


# ---------------------------------------------------------------------------
# Probing and stream choice
# ---------------------------------------------------------------------------


def probe_media(path: Path, ffprobe_path: Path | None = None) -> MediaInfo:
    media_path = Path(path).expanduser()
    if not media_path.is_file():
        raise DubSyncError(f"Media file not found: {media_path}")
    ffprobe = core.resolve_binary("ffprobe", ffprobe_path)
    command = [
        str(ffprobe),
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration,start_time:"
            "stream=index,codec_type,codec_name,channels,avg_frame_rate,r_frame_rate:"
            "stream_tags=language,title:stream_disposition=default,comment,visual_impaired"
        ),
        "-of",
        "json",
        str(media_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        details = result.stderr.strip() or result.stdout.strip()
        raise DubSyncError(f"ffprobe failed for {media_path}:\n{details}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as error:
        raise DubSyncError(f"ffprobe returned invalid JSON for {media_path}: {error}") from error
    return parse_probe_payload(media_path, payload)


def parse_probe_payload(path: Path, payload: dict) -> MediaInfo:
    format_info = payload.get("format") or {}
    duration = _positive_float(format_info.get("duration"))
    start = _finite_float(format_info.get("start_time")) or 0.0
    audio: list[StreamInfo] = []
    subtitle_count = 0
    video_fps: Fraction | None = None
    for raw in payload.get("streams", []):
        stream_type = str(raw.get("codec_type") or "")
        if stream_type == "video" and video_fps is None:
            disposition = raw.get("disposition") or {}
            if disposition.get("attached_pic"):
                continue
            video_fps = _parse_rate(raw.get("avg_frame_rate")) or _parse_rate(raw.get("r_frame_rate"))
        elif stream_type == "subtitle":
            subtitle_count += 1
        elif stream_type == "audio":
            tags = raw.get("tags") or {}
            disposition = raw.get("disposition") or {}
            channels = raw.get("channels")
            audio.append(
                StreamInfo(
                    index=int(raw.get("index", 0)),
                    relative_index=len(audio),
                    codec=str(raw.get("codec_name") or ""),
                    language=str(tags.get("language") or ""),
                    title=str(tags.get("title") or ""),
                    channels=int(channels) if channels is not None else None,
                    default=bool(disposition.get("default")),
                    commentary=bool(disposition.get("comment")),
                    visual_impaired=bool(disposition.get("visual_impaired")),
                )
            )
    return MediaInfo(Path(path), duration, start, video_fps, tuple(audio), subtitle_count)


def _positive_float(value: object) -> float | None:
    number = _finite_float(value)
    return number if number is not None and number > 0 else None


def _finite_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_rate(value: object) -> Fraction | None:
    text = str(value or "").strip()
    if not text or text in {"0/0", "0"}:
        return None
    try:
        rate = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def language_base(code: str) -> str:
    text = (code or "").strip().lower().replace("_", "-")
    if not text or text in {"und", "mul", "zxx", "mis"}:
        return ""
    base = text.split("-", 1)[0]
    try:
        import mkv_track_organizer as organizer

        normalized = organizer.base_language_code(organizer.normalize_language_code(base))
        if normalized and normalized != "und":
            return normalized
    except Exception:
        pass
    return base


def choose_stream_pair(
    reference: Sequence[StreamInfo],
    source: Sequence[StreamInfo],
    reference_stream: int | None = None,
    source_stream: int | None = None,
    channel_mode: str = "auto",
) -> StreamPair:
    """Pick the audio streams that make the most reliable comparison.

    Same-language pairs are preferred (English first, because the original
    soundtrack is the usual common ground). Commentary and audio description
    are avoided. When no language is shared the comparison uses only the front
    left/right channels, which carry music and effects while most dialogue sits
    in the centre channel.
    """
    if not reference:
        raise DubSyncError("The reference file has no audio tracks.")
    if not source:
        raise DubSyncError("The dub source has no audio tracks.")

    def pick(streams: Sequence[StreamInfo], relative_index: int | None, label: str) -> StreamInfo | None:
        if relative_index is None:
            return None
        for stream in streams:
            if stream.relative_index == relative_index:
                return stream
        raise DubSyncError(f"The {label} has no audio stream {relative_index}.")

    forced_reference = pick(reference, reference_stream, "reference")
    forced_source = pick(source, source_stream, "dub source")
    reference_candidates = [forced_reference] if forced_reference else list(reference)
    source_candidates = [forced_source] if forced_source else list(source)

    best: tuple[tuple, StreamInfo, StreamInfo] | None = None
    for ref in reference_candidates:
        for src in source_candidates:
            ref_lang = language_base(ref.language)
            src_lang = language_base(src.language)
            same = bool(ref_lang) and ref_lang == src_lang
            rank = (
                0 if same else 1,
                0 if same and ref_lang == "eng" else 1,
                int(ref.is_secondary) + int(src.is_secondary),
                0 if (ref.channels or 2) >= 3 and (src.channels or 2) >= 3 else 1,
                0 if ref.default else 1,
                ref.relative_index,
                0 if src.default else 1,
                src.relative_index,
            )
            if best is None or rank < best[0]:
                best = (rank, ref, src)

    assert best is not None
    _rank, ref, src = best
    same_language = bool(language_base(ref.language)) and language_base(ref.language) == language_base(src.language)
    if channel_mode == "auto":
        multichannel = (ref.channels or 2) >= 3 and (src.channels or 2) >= 3
        channel_mode = "mix" if same_language or not multichannel else "front"
    if channel_mode not in {"mix", "front"}:
        raise DubSyncError(f"Unknown channel mode: {channel_mode}")

    if same_language:
        reason = f"both files have {language_base(ref.language) or 'the same language'} audio"
    elif channel_mode == "front":
        reason = "no shared language; comparing front left/right channels (music and effects)"
    else:
        reason = "no shared language; comparing full mixes (lower confidence expected)"
    return StreamPair(ref, src, same_language, channel_mode, reason)


# ---------------------------------------------------------------------------
# Signal helpers
# ---------------------------------------------------------------------------


SEEK_PREROLL_SECONDS = 1.5
_PTS_PATTERN = re.compile(r"\bpts_time:\s*(-?\d+(?:\.\d+)?)")


def decode_window(
    media: MediaInfo,
    stream: StreamInfo,
    start_seconds: float,
    duration_seconds: float,
    channel_mode: str = "mix",
    ffmpeg_path: Path | None = None,
    cancel_callback: Callable[[], bool] | None = None,
) -> tuple[np.ndarray, float]:
    """Decode mono analysis audio starting at a presentation timestamp.

    FFmpeg's Matroska seeking can land a few audio frames after the requested
    position (seen with multi-track audio-only files), and accurate seeking
    cannot recover from that. So decoding starts a little earlier without
    trimming, the real timestamp of the first decoded frame is read from
    ``ashowinfo``, and the samples are trimmed here. Returns the samples and
    the presentation timestamp of the first returned sample.
    """
    # Keyframe/cue spacing can make the demuxer land several seconds early; that only costs
    # decode time. Landing late (a few frames, seen with audio-only files) is what the
    # first-frame timestamp below corrects for.
    ffmpeg = core.resolve_binary("ffmpeg", ffmpeg_path)
    seek = max(0.0, start_seconds - media.start_seconds - SEEK_PREROLL_SECONDS)
    # With -copyts the output end is an absolute presentation timestamp, so the window ends at
    # the same place however far before the target the demuxer landed (keyframe/cue spacing).
    end_seconds = start_seconds + duration_seconds + 0.25
    filters = ["ashowinfo"]
    if channel_mode == "front" and (stream.channels or 0) >= 2:
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")
    command = [
        str(ffmpeg),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "info",
        "-noaccurate_seek",
        "-ss",
        f"{seek:.6f}",
        "-copyts",
        "-i",
        str(media.path),
        "-map",
        f"0:a:{stream.relative_index}",
        "-to",
        f"{end_seconds:.6f}",
        "-vn",
        "-sn",
        "-dn",
        "-af",
        ",".join(filters),
        "-ac",
        "1",
        "-ar",
        str(ANALYSIS_SAMPLE_RATE),
        "-f",
        "f32le",
        "-",
    ]
    result = core.run_capture(command, cancel_callback)
    samples = np.frombuffer(result.stdout, dtype=np.float32).astype(np.float64)
    match = _PTS_PATTERN.search(result.stderr.decode("utf-8", errors="replace"))
    first_pts = float(match.group(1)) if match else media.start_seconds + seek
    drop = int(round((start_seconds - first_pts) * ANALYSIS_SAMPLE_RATE))
    if drop > 0:
        samples = samples[drop:]
        first_pts += drop / ANALYSIS_SAMPLE_RATE
    keep = int(round(duration_seconds * ANALYSIS_SAMPLE_RATE))
    return samples[:keep], first_pts


def loudness_envelope(audio: np.ndarray, sample_rate: int = ANALYSIS_SAMPLE_RATE) -> np.ndarray:
    frame = max(1, int(round(ENVELOPE_FRAME_SECONDS * sample_rate)))
    hop = max(1, int(round(ENVELOPE_HOP_SECONDS * sample_rate)))
    audio = np.asarray(audio, dtype=np.float64)
    if audio.size < frame:
        return np.zeros(0, dtype=np.float64)
    count = 1 + (audio.size - frame) // hop
    squared = np.concatenate(([0.0], np.cumsum(audio * audio)))
    starts = np.arange(count) * hop
    energy = (squared[starts + frame] - squared[starts]) / frame
    return np.log10(np.sqrt(np.maximum(energy, 0.0)) + 1e-4)


def time_scale(values: np.ndarray, ratio: float) -> np.ndarray:
    """Resample a uniformly sampled signal so it lasts ``ratio`` times longer."""
    values = np.asarray(values, dtype=np.float64)
    if values.size < 2 or abs(ratio - 1.0) < 1e-9:
        return values
    length = max(2, int(round(values.size * ratio)))
    positions = np.arange(length) / ratio
    return np.interp(positions, np.arange(values.size), values)


def normalized_cross_correlation(template: np.ndarray, signal: np.ndarray) -> np.ndarray:
    """Pearson correlation of ``template`` against every full overlap in ``signal``."""
    template = np.asarray(template, dtype=np.float64)
    signal = np.asarray(signal, dtype=np.float64)
    n = template.size
    lags = signal.size - n + 1
    if n < 2 or lags < 1:
        return np.zeros(0, dtype=np.float64)
    centered = template - template.mean()
    template_norm = math.sqrt(float(np.dot(centered, centered)))
    if template_norm < 1e-9:
        return np.zeros(lags, dtype=np.float64)

    size = 1 << int(math.ceil(math.log2(signal.size + n)))
    spectrum = np.fft.rfft(signal, size) * np.conj(np.fft.rfft(centered, size))
    raw = np.fft.irfft(spectrum, size)[:lags]

    sums = np.concatenate(([0.0], np.cumsum(signal)))
    squares = np.concatenate(([0.0], np.cumsum(signal * signal)))
    window_sum = sums[n:] - sums[:-n]
    window_squares = squares[n:] - squares[:-n]
    variance = np.maximum(window_squares - window_sum * window_sum / n, 0.0)
    deviation = np.sqrt(variance)
    with np.errstate(divide="ignore", invalid="ignore"):
        ncc = np.where(deviation > 1e-9 * math.sqrt(n), raw / (template_norm * deviation), 0.0)
    return np.clip(ncc, -1.0, 1.0)


def correlation_peak(ncc: np.ndarray, exclusion: int) -> tuple[float, float, float]:
    """Return (sub-sample lag, peak value, peak minus best competing peak)."""
    if ncc.size == 0:
        return 0.0, 0.0, 0.0
    best = int(np.argmax(ncc))
    peak = float(ncc[best])
    offset = core.parabolic_subsample_peak(ncc, best)
    lo = max(0, best - exclusion)
    hi = min(ncc.size, best + exclusion + 1)
    competitors = np.concatenate((ncc[:lo], ncc[hi:]))
    second = float(np.max(competitors)) if competitors.size else 0.0
    return best + offset, peak, max(0.0, peak - max(second, 0.0))


def highpass(audio: np.ndarray) -> np.ndarray:
    audio = np.asarray(audio, dtype=np.float64)
    if audio.size < 2:
        return audio
    return np.diff(audio, prepend=audio[0])


# ---------------------------------------------------------------------------
# Probing passes
# ---------------------------------------------------------------------------


def locate_window(
    reference_audio: np.ndarray,
    source_audio: np.ndarray,
    ratio: float,
    refine: bool = True,
) -> tuple[float, float, float, bool]:
    """Locate a reference window inside a longer source window.

    Returns (start of the match in source seconds relative to the source
    window, envelope score, uniqueness, refined flag).
    """
    reference_env = time_scale(loudness_envelope(reference_audio), ratio)
    source_env = loudness_envelope(source_audio)
    ncc = normalized_cross_correlation(reference_env, source_env)
    if ncc.size == 0:
        return 0.0, 0.0, 0.0, False
    exclusion = int(round(1.0 / ENVELOPE_HOP_SECONDS))
    lag, score, uniqueness = correlation_peak(ncc, exclusion)
    start_seconds = lag * ENVELOPE_HOP_SECONDS
    if not refine or score < MIN_MATCH_SCORE:
        return start_seconds, score, uniqueness, False

    refined = refine_on_waveform(reference_audio, source_audio, ratio, start_seconds)
    if refined is None:
        return start_seconds, score, uniqueness, False
    return refined, score, uniqueness, True


def refine_on_waveform(
    reference_audio: np.ndarray,
    source_audio: np.ndarray,
    ratio: float,
    coarse_start_seconds: float,
    radius_seconds: float = 0.015,
) -> float | None:
    rate = ANALYSIS_SAMPLE_RATE
    template = highpass(time_scale(reference_audio, ratio))
    signal = highpass(source_audio)
    radius = int(round(radius_seconds * rate))
    centre = int(round(coarse_start_seconds * rate))
    lo = max(0, centre - radius)
    hi = min(signal.size - template.size, centre + radius)
    if hi <= lo:
        return None
    segment = signal[lo : hi + template.size]
    ncc = normalized_cross_correlation(template, segment)
    if ncc.size < 3:
        return None
    best = int(np.argmax(ncc))
    if ncc[best] < 0.20 or best == 0 or best == ncc.size - 1:
        return None
    offset = core.parabolic_subsample_peak(ncc, best)
    return (lo + best + offset) / rate


def probe_positions(start: float, end: float, count: int) -> list[float]:
    if count <= 0 or end <= start:
        return []
    if count == 1:
        return [(start + end) / 2.0]
    step = (end - start) / (count - 1)
    return [start + index * step for index in range(count)]


def run_coarse_pass(
    settings: DubSyncSettings,
    reference: MediaInfo,
    source: MediaInfo,
    pair: StreamPair,
    ratio_hint: float,
    event: Callable[[str], None],
    step: Callable[[], None],
    cancel_callback: Callable[[], bool] | None,
) -> list[SyncProbe]:
    duration = reference.duration_seconds or 0.0
    window = min(settings.coarse_window_seconds, max(5.0, duration * 0.1))
    positions = [
        reference.start_seconds + position
        for position in probe_positions(
            duration * 0.12, max(duration * 0.12, duration * 0.88 - window), settings.coarse_probe_count
        )
    ]
    probes: list[SyncProbe] = []
    for index, position in enumerate(positions, start=1):
        core.ensure_not_cancelled(cancel_callback)
        search = settings.coarse_search_seconds + 0.003 * position
        predicted = position * ratio_hint
        source_start = max(source.start_seconds, predicted - search)
        source_length = window * ratio_hint + (predicted - source_start) + search
        event(f"Coarse search {index}/{len(positions)} at {core.format_time(position)}")
        reference_audio, reference_start = decode_window(
            reference, pair.reference, position, window, pair.channel_mode, settings.ffmpeg_path, cancel_callback
        )
        source_audio, source_start = decode_window(
            source, pair.source, source_start, source_length, pair.channel_mode, settings.ffmpeg_path, cancel_callback
        )
        step()
        if reference_audio.size == 0 or source_audio.size == 0:
            continue
        match_start, score, uniqueness, _refined = locate_window(reference_audio, source_audio, ratio_hint, refine=False)
        reference_centre = reference_start + window / 2.0
        source_centre = source_start + match_start + window * ratio_hint / 2.0
        probe = SyncProbe(reference_centre, source_centre, score, uniqueness)
        event(
            f"  offset {probe.offset_seconds * 1000:+.0f} ms, match {score:.2f}"
            + ("" if probe.is_strong else " (weak)")
        )
        probes.append(probe)
    return probes


def coarse_model(probes: Sequence[SyncProbe], ratio_hint: float) -> tuple[float, float, int] | None:
    """Return (intercept, ratio, supporting probes) from the coarse probes."""
    strong = [probe for probe in probes if probe.is_strong]
    if not strong:
        return None
    candidates = {float(ratio.value) for ratio in known_speed_ratios()}
    candidates.add(ratio_hint)
    for i, first in enumerate(strong):
        for second in strong[i + 1 :]:
            span = second.reference_seconds - first.reference_seconds
            if abs(span) >= 60.0:
                slope = (second.source_seconds - first.source_seconds) / span
                if 0.9 < slope < 1.1:
                    candidates.add(slope)

    best: tuple[tuple[int, float], float, float] | None = None
    for ratio in candidates:
        intercepts = np.array([probe.source_seconds - ratio * probe.reference_seconds for probe in strong])
        for centre in intercepts:
            support = np.abs(intercepts - centre) <= COARSE_TOLERANCE_SECONDS
            count = int(np.sum(support))
            spread = float(np.sum(np.abs(intercepts[support] - centre)))
            key = (count, -spread)
            if best is None or key > best[0]:
                best = (key, float(np.median(intercepts[support])), ratio)
    if best is None:
        return None
    (count, _spread), intercept, ratio = best
    if count < 2 and len(strong) > 1:
        return None
    return intercept, ratio, count


def run_fine_pass(
    settings: DubSyncSettings,
    reference: MediaInfo,
    source: MediaInfo,
    pair: StreamPair,
    intercept: float,
    ratio: float,
    margin: float,
    event: Callable[[str], None],
    step: Callable[[], None],
    cancel_callback: Callable[[], bool] | None,
) -> list[SyncProbe]:
    duration = reference.duration_seconds or 0.0
    source_end = source.start_seconds + (source.duration_seconds or float("inf"))
    window = min(settings.probe_window_seconds, max(4.0, duration / max(4, settings.probe_count)))
    positions = [
        reference.start_seconds + position
        for position in probe_positions(
            duration * 0.02, max(duration * 0.02, duration * 0.98 - window), settings.probe_count
        )
    ]
    probes: list[SyncProbe] = []
    for index, position in enumerate(positions, start=1):
        core.ensure_not_cancelled(cancel_callback)
        predicted = intercept + ratio * position
        reference_centre = position + window / 2.0
        if predicted < source.start_seconds or predicted + window * ratio > source_end:
            probes.append(SyncProbe(reference_centre, intercept + ratio * reference_centre, 0.0, 0.0, status="uncovered"))
            step()
            continue
        source_start = max(source.start_seconds, predicted - margin)
        source_length = window * ratio + (predicted - source_start) + margin
        reference_audio, reference_start = decode_window(
            reference, pair.reference, position, window, pair.channel_mode, settings.ffmpeg_path, cancel_callback
        )
        source_audio, source_start = decode_window(
            source, pair.source, source_start, source_length, pair.channel_mode, settings.ffmpeg_path, cancel_callback
        )
        step()
        if reference_audio.size == 0 or source_audio.size == 0:
            probes.append(SyncProbe(reference_centre, intercept + ratio * reference_centre, 0.0, 0.0, status="uncovered"))
            continue
        match_start, score, uniqueness, refined = locate_window(reference_audio, source_audio, ratio)
        reference_centre = reference_start + window / 2.0
        source_centre = source_start + match_start + window * ratio / 2.0
        probe = SyncProbe(reference_centre, source_centre, score, uniqueness, refined)
        event(
            f"Point {index}/{len(positions)} at {core.format_time(position)}: "
            f"offset {probe.offset_seconds * 1000:+.1f} ms, match {score:.2f}"
            + ("" if probe.is_strong else " (weak)")
        )
        probes.append(probe)
    return probes


# ---------------------------------------------------------------------------
# Fitting and judgement
# ---------------------------------------------------------------------------


def fit_sync_model(
    probes: Sequence[SyncProbe],
    tolerance: float = INLIER_TOLERANCE_SECONDS,
) -> tuple[SyncModel, np.ndarray] | None:
    """Robust line fit over strong probes, snapping to known frame-rate ratios.

    Returns the model and a boolean inlier mask aligned with ``probes``.
    """
    strong_indices = [index for index, probe in enumerate(probes) if probe.status == "pending" and probe.is_strong]
    if len(strong_indices) < 2:
        return None
    t = np.array([probes[index].reference_seconds for index in strong_indices])
    s = np.array([probes[index].source_seconds for index in strong_indices])

    def evaluate(a: float, b: float) -> tuple[np.ndarray, np.ndarray]:
        residual = s - (a + b * t)
        return residual, np.abs(residual) <= tolerance

    hypotheses: list[tuple[float, float]] = []
    for ratio in known_speed_ratios():
        b = float(ratio.value)
        hypotheses.append((float(np.median(s - b * t)), b))
    for i in range(len(t)):
        for j in range(i + 1, len(t)):
            span = t[j] - t[i]
            if abs(span) < 30.0:
                continue
            b = (s[j] - s[i]) / span
            if 0.9 < b < 1.1:
                hypotheses.append((s[i] - b * t[i], b))

    best_key: tuple[int, float] | None = None
    best_mask: np.ndarray | None = None
    for a, b in hypotheses:
        residual, mask = evaluate(a, b)
        key = (int(mask.sum()), -float(np.sum(np.abs(residual[mask]))))
        if best_key is None or key > best_key:
            best_key, best_mask = key, mask
    assert best_mask is not None

    mask = best_mask
    a = b = 0.0
    standard_error = float("inf")
    for _ in range(4):
        if mask.sum() >= 2 and np.ptp(t[mask]) > 0:
            a, b, standard_error = _least_squares(t[mask], s[mask])
        elif mask.sum() >= 1:
            b = 1.0
            a = float(np.median(s[mask] - t[mask]))
        _residual, new_mask = evaluate(a, b)
        if new_mask.sum() < 1 or np.array_equal(new_mask, mask):
            mask = new_mask if new_mask.sum() >= 1 else mask
            break
        mask = new_mask

    measured_ratio = b
    snapped: SpeedRatio | None = None
    residual, _ = evaluate(a, b)
    base_rms = float(np.sqrt(np.mean(residual[mask] ** 2))) if mask.any() else float("inf")
    snap_tolerance = max(2.5e-5, 4.0 * (standard_error if math.isfinite(standard_error) else 0.0))
    for ratio in sorted(known_speed_ratios(), key=lambda item: abs(float(item.value) - b)):
        value = float(ratio.value)
        if abs(value - b) > snap_tolerance:
            break
        snapped_a = float(np.mean(s[mask] - value * t[mask])) if mask.any() else a
        snapped_residual = s[mask] - (snapped_a + value * t[mask])
        snapped_rms = float(np.sqrt(np.mean(snapped_residual**2))) if snapped_residual.size else float("inf")
        if snapped_rms <= max(base_rms * 1.5, base_rms + 0.003):
            snapped = ratio
            a, b = snapped_a, value
            break

    _residual, mask = evaluate(a, b)
    full_mask = np.zeros(len(probes), dtype=bool)
    for position, index in enumerate(strong_indices):
        full_mask[index] = bool(mask[position])
    model = SyncModel(a, b, measured_ratio, standard_error if math.isfinite(standard_error) else 0.0, snapped)
    return model, full_mask


def _least_squares(t: np.ndarray, s: np.ndarray) -> tuple[float, float, float]:
    design = np.vstack([t, np.ones_like(t)]).T
    (slope, intercept), *_ = np.linalg.lstsq(design, s, rcond=None)
    slope = float(slope)
    intercept = float(intercept)
    residual = s - (intercept + slope * t)
    dof = max(1, t.size - 2)
    sigma = math.sqrt(float(np.sum(residual**2)) / dof)
    spread = float(np.sum((t - t.mean()) ** 2))
    standard_error = sigma / math.sqrt(spread) if spread > 0 else float("inf")
    return intercept, slope, standard_error


def classify_probes(
    probes: Sequence[SyncProbe],
    model: SyncModel | None,
    inliers: np.ndarray | None,
) -> list[SyncProbe]:
    classified: list[SyncProbe] = []
    for index, probe in enumerate(probes):
        if probe.status == "uncovered":
            classified.append(probe)
            continue
        residual = probe.source_seconds - model.source_time(probe.reference_seconds) if model else 0.0
        if not probe.is_strong:
            status = "weak"
        elif inliers is not None and inliers[index]:
            status = "match"
        else:
            status = "outlier"
        classified.append(
            SyncProbe(
                probe.reference_seconds,
                probe.source_seconds,
                probe.score,
                probe.uniqueness,
                probe.refined,
                status,
                residual,
            )
        )
    return classified


def find_mismatch_zones(
    probes: Sequence[SyncProbe],
    duration: float,
    window_seconds: float,
    timeline_start: float = 0.0,
) -> list[MismatchZone]:
    zones: list[MismatchZone] = []
    ordered = sorted((probe for probe in probes if probe.status != "uncovered"), key=lambda item: item.reference_seconds)
    if not ordered:
        return zones
    first_probe, last_probe = ordered[0], ordered[-1]

    def position_of(start: float, end: float) -> str:
        if duration and end - timeline_start <= duration * 0.12:
            return "start"
        if duration and start - timeline_start >= duration * 0.85:
            return "end"
        return "middle"

    def flush(run: list[SyncProbe], kind: str) -> None:
        if not run:
            return
        if kind == "unclear" and len(run) < 3:
            return
        start = max(timeline_start, run[0].reference_seconds - window_seconds / 2.0)
        end = run[-1].reference_seconds + window_seconds / 2.0
        change = float(np.median([probe.residual_seconds for probe in run])) * 1000.0 if kind == "offset-change" else None
        position = position_of(start, end)
        persistent = False
        if kind == "offset-change":
            if len(run) == 1 and position == "middle":
                kind = "isolated"
            elif position == "middle" and (run[0] is first_probe or run[-1] is last_probe):
                persistent = True
        zones.append(MismatchZone(kind, start, end, len(run), change, position, persistent))

    outlier_run: list[SyncProbe] = []
    weak_run: list[SyncProbe] = []
    for probe in ordered:
        if probe.status == "outlier":
            outlier_run.append(probe)
        else:
            flush(outlier_run, "offset-change")
            outlier_run = []
        if probe.status == "weak":
            weak_run.append(probe)
        else:
            flush(weak_run, "unclear")
            weak_run = []
    flush(outlier_run, "offset-change")
    flush(weak_run, "unclear")
    return zones


def judge_confidence(
    probes: Sequence[SyncProbe],
    model: SyncModel | None,
    zones: Sequence[MismatchZone],
) -> tuple[str, int, float, float, list[str]]:
    covered = [probe for probe in probes if probe.status != "uncovered"]
    matches = [probe for probe in covered if probe.status == "match"]
    warnings: list[str] = []
    if model is None or len(matches) < 2:
        return "low", 0, 0.0, 0.0, ["Not enough matching points to trust any correction."]

    residuals_ms = np.abs(np.array([probe.residual_seconds for probe in matches])) * 1000.0
    p95 = float(np.percentile(residuals_ms, 95))
    worst = float(np.max(residuals_ms))
    inlier_ratio = len(matches) / max(1, len(covered))
    covered_span = (covered[-1].reference_seconds - covered[0].reference_seconds) if len(covered) > 1 else 0.0
    match_times = sorted(probe.reference_seconds for probe in matches)
    match_span = match_times[-1] - match_times[0]
    span_ratio = match_span / covered_span if covered_span > 0 else 0.0
    middle_changes = [zone for zone in zones if zone.kind == "offset-change" and zone.position == "middle"]

    score = 100.0
    score *= min(1.0, inlier_ratio / 0.85)
    score *= min(1.0, span_ratio / 0.85)
    score *= 1.0 if p95 <= 10.0 else max(0.2, 10.0 / p95)
    score *= min(1.0, len(matches) / 12.0)
    if any(zone.persistent for zone in middle_changes):
        score *= 0.4
    elif middle_changes:
        score *= 0.7
    if model.snapped is None and abs(model.ratio - 1.0) > 1e-5:
        score *= 0.85
    score_int = int(round(max(0.0, min(100.0, score))))

    if len(matches) >= 12 and inlier_ratio >= 0.75 and p95 <= 15.0 and span_ratio >= 0.8 and not middle_changes:
        level = "high"
    elif len(matches) >= 6 and inlier_ratio >= 0.5 and p95 <= 35.0 and span_ratio >= 0.5:
        level = "medium"
    else:
        level = "low"

    persistent_changes = [zone for zone in middle_changes if zone.persistent]
    if persistent_changes:
        warnings.append(
            "Part of the film runs with a different offset (an edit difference), so one correction "
            "cannot sync the whole film."
        )
        level = "low"
    elif middle_changes:
        warnings.append(
            "The timing differs in a short stretch in the middle of the film; the rest is in sync. "
            "Check the zones listed below."
        )
        if level == "high":
            level = "medium"
    if model.snapped is None and abs(model.ratio - 1.0) > 1e-5:
        warnings.append(
            f"Speed difference {format_ratio_ppm(model.ratio)} does not match a standard frame-rate change; "
            "the measured value is used as is."
        )
    if inlier_ratio < 0.5:
        warnings.append("Fewer than half of the sampled points agree with the correction.")
    if span_ratio < 0.5:
        warnings.append("The matching points cover only part of the film.")
    return level, score_int, p95, worst, warnings


def format_ratio_ppm(ratio: float) -> str:
    return f"{(ratio - 1.0) * 100:+.4f}%"


def correction_from_model(model: SyncModel) -> SyncCorrection:
    """mkvmerge applies ``ts * stretch + delay`` to the source timestamps."""
    if model.snapped is not None:
        if model.snapped.is_identity:
            return SyncCorrection(int(round(-model.intercept_seconds * 1000.0)))
        stretch: Fraction | float = model.snapped.stretch
    elif abs(model.ratio - 1.0) <= 1e-6:
        return SyncCorrection(int(round(-model.intercept_seconds * 1000.0)))
    else:
        stretch = 1.0 / model.ratio
    delay_ms = int(round(-model.intercept_seconds * float(stretch) * 1000.0))
    return SyncCorrection(delay_ms, stretch)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def analyze(
    settings: DubSyncSettings,
    event_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    cancel_callback: Callable[[], bool] | None = None,
) -> DubSyncResult:
    def event(message: str) -> None:
        core.emit(event_callback, message)

    reference = probe_media(settings.reference_path, settings.ffprobe_path)
    source = probe_media(settings.source_path, settings.ffprobe_path)
    core.resolve_binary("ffmpeg", settings.ffmpeg_path)
    if not reference.duration_seconds:
        raise DubSyncError("Could not read the reference duration.")
    pair = choose_stream_pair(
        reference.audio,
        source.audio,
        settings.reference_stream,
        settings.source_stream,
        settings.channel_mode,
    )
    event(f"Reference audio: {pair.reference.label}")
    event(f"Dub audio used for comparison: {pair.source.label}")
    event(f"Comparison: {pair.reason}")

    fps_hint = speed_ratio_from_fps(reference.video_fps, source.video_fps)
    ratio_hint = 1.0
    if fps_hint is not None:
        ratio_hint = float(fps_hint.value)
        event(f"Frame-rate hint from video tracks: {fps_hint.label}")
    elif source.duration_seconds and reference.duration_seconds:
        duration_ratio = source.duration_seconds / reference.duration_seconds
        if abs(duration_ratio - 1.0) > 0.02:
            closest = min(known_speed_ratios(), key=lambda item: abs(float(item.value) - duration_ratio))
            if abs(float(closest.value) - duration_ratio) < 0.01:
                ratio_hint = float(closest.value)
                event(f"Duration difference suggests {closest.label}")

    total_steps = settings.coarse_probe_count + settings.probe_count
    done = 0

    def step() -> None:
        nonlocal done
        done += 1
        if progress_callback:
            progress_callback(min(done, total_steps), total_steps)

    coarse_probes = run_coarse_pass(settings, reference, source, pair, ratio_hint, event, step, cancel_callback)
    coarse = coarse_model(coarse_probes, ratio_hint)
    if coarse is None:
        event("Coarse search was inconclusive; retrying with a wider search")
        wider = DubSyncSettings(
            **{
                **asdict(settings),
                "coarse_search_seconds": max(settings.coarse_search_seconds * 4, 180.0),
                "coarse_probe_count": max(settings.coarse_probe_count, 7),
            }
        )
        total_steps += wider.coarse_probe_count
        coarse_probes = run_coarse_pass(wider, reference, source, pair, ratio_hint, event, step, cancel_callback)
        coarse = coarse_model(coarse_probes, ratio_hint)
    if coarse is None:
        raise DubSyncError(
            "Could not find the reference audio inside the dub source. "
            "Check that both files are the same film and edition, or pick other audio tracks."
        )
    intercept, ratio, support = coarse
    event(
        f"Rough alignment: offset {intercept * 1000:+.0f} ms, speed {format_ratio_ppm(ratio)} "
        f"({support} coarse point(s) agree)"
    )
    margin = settings.fine_margin_seconds if support >= 3 else max(settings.fine_margin_seconds, 10.0)

    fine_probes = run_fine_pass(
        settings, reference, source, pair, intercept, ratio, margin, event, step, cancel_callback
    )
    fitted = fit_sync_model(fine_probes)
    model, inliers = fitted if fitted else (None, None)
    probes = classify_probes(fine_probes, model, inliers)
    window = min(settings.probe_window_seconds, max(4.0, reference.duration_seconds / max(4, settings.probe_count)))
    zones = find_mismatch_zones(probes, reference.duration_seconds, window, reference.start_seconds)
    level, score, p95, worst, warnings = judge_confidence(probes, model, zones)

    notes: list[str] = []
    if not pair.same_language:
        warnings.insert(0, "No shared language between the files; the comparison relies on music and effects.")
    if fps_hint is not None and model is not None:
        if model.snapped is None or model.snapped.value != fps_hint.value:
            warnings.append(
                f"Video frame rates suggest {fps_hint.label}, but the audio measured {format_ratio_ppm(model.ratio)}."
            )
        else:
            notes.append("Video frame rates agree with the measured speed difference.")
    if reference.start_seconds or source.start_seconds:
        notes.append(
            f"Container start times: reference {reference.start_seconds:.3f} s, dub source {source.start_seconds:.3f} s."
        )

    correction = correction_from_model(model) if model else None
    if correction and correction.has_stretch and abs(float(correction.stretch) - 1.0) > 0.005:
        warnings.append(
            f"The speed change is large ({format_ratio_ppm(1.0 / float(correction.stretch))}); stretching "
            "timestamps without re-encoding is unlikely to play cleanly at this size."
        )
    if correction and correction.has_stretch:
        notes.append(
            "The speed correction only rescales timestamps (no re-encode). Players that follow audio timestamps "
            "play it correctly; some players ignore it or glitch, so spot-check the end of the film."
        )

    return DubSyncResult(
        reference=reference,
        source=source,
        pair=pair,
        probes=tuple(probes),
        model=model,
        correction=correction,
        confidence=level,
        confidence_score=score,
        matched_probes=sum(1 for probe in probes if probe.status == "match"),
        covered_probes=sum(1 for probe in probes if probe.status != "uncovered"),
        residual_p95_ms=p95,
        residual_max_ms=worst,
        zones=tuple(zones),
        warnings=tuple(warnings),
        notes=tuple(notes),
        fps_hint=fps_hint,
    )


def summary_lines(result: DubSyncResult) -> list[str]:
    lines: list[str] = []
    lines.append(f"Reference: {result.reference.path.name}")
    lines.append(f"Dub source: {result.source.path.name}")
    lines.append(f"Compared: {result.pair.reference.label}  <->  {result.pair.source.label}")
    if result.model is None or result.correction is None:
        lines.append("Result: no reliable synchronisation found.")
    else:
        model = result.model
        offset_ms = model.intercept_seconds * 1000.0
        lines.append(f"Offset: dub source is {abs(offset_ms):.1f} ms {'late' if offset_ms > 0 else 'early'} at the start")
        if model.snapped is not None and not model.snapped.is_identity:
            lines.append(
                f"Speed: {model.snapped.label} (stretch {format_stretch(model.snapped.stretch)}, "
                f"measured {format_ratio_ppm(model.measured_ratio)})"
            )
        elif model.snapped is not None:
            lines.append(f"Speed: same speed (measured {format_ratio_ppm(model.measured_ratio)})")
        else:
            lines.append(f"Speed: {format_ratio_ppm(model.ratio)} (non-standard)")
        lines.append(f"mkvmerge sync for the dub tracks: {result.correction.mkvmerge_value}")
    lines.append(
        f"Confidence: {result.confidence.upper()} ({result.confidence_score}/100) - "
        f"{result.matched_probes} of {result.covered_probes} points agree, "
        f"95% within +/-{result.residual_p95_ms:.1f} ms"
    )
    for zone in result.zones:
        lines.append(f"Zone: {zone.description}")
    for warning in result.warnings:
        lines.append(f"Warning: {warning}")
    for note in result.notes:
        lines.append(f"Note: {note}")
    return lines


def result_to_dict(result: DubSyncResult) -> dict:
    def convert(value):
        if isinstance(value, Fraction):
            return f"{value.numerator}/{value.denominator}"
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [convert(item) for item in value]
        return value

    payload = convert(asdict(result))
    payload["summary"] = summary_lines(result)
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure how a dub source lines up with a reference remux.")
    parser.add_argument("reference", type=Path, help="Reference remux (supplies video and the timeline).")
    parser.add_argument("source", type=Path, help="File with the dub audio tracks to synchronise.")
    parser.add_argument("--reference-stream", type=int, default=None, help="Reference audio stream (0-based).")
    parser.add_argument("--source-stream", type=int, default=None, help="Dub source audio stream (0-based).")
    parser.add_argument("--channel-mode", choices=["auto", "mix", "front"], default="auto")
    parser.add_argument("--points", type=int, default=36, help="Number of fine sampling points.")
    parser.add_argument("--json", type=Path, default=None, help="Write the full result as JSON.")
    args = parser.parse_args(argv)

    settings = DubSyncSettings(
        reference_path=args.reference,
        source_path=args.source,
        reference_stream=args.reference_stream,
        source_stream=args.source_stream,
        channel_mode=args.channel_mode,
        probe_count=args.points,
    )
    try:
        result = analyze(settings, event_callback=print)
    except core.AudioSyncError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    print()
    for line in summary_lines(result):
        print(line)
    if args.json:
        args.json.write_text(json.dumps(result_to_dict(result), indent=2), encoding="utf-8")
    return 0 if result.usable else 1


if __name__ == "__main__":
    raise SystemExit(main())
