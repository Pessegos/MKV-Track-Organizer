"""Turn a dub sync analysis into one merged Organizer remux.

The reference remux supplies video, its own audio, subtitles and chapters. The
dub source contributes the extra languages, every track shifted with the same
mkvmerge ``--sync`` correction. Tracks from the dub source that the reference
already has (normally the original-language audio) and audio description are
left out by default; the caller can change any decision before running.
"""

from __future__ import annotations

import argparse
import copy
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import dub_sync
import mkv_track_organizer as organizer


REFERENCE_SOURCE = 0
DUB_SOURCE = 1


@dataclass(frozen=True)
class TrackDecision:
    source_index: int
    track_id: int
    track_type: str
    language: str
    name: str
    codec: str
    include: bool
    reason: str = ""

    @property
    def selection_key(self) -> str:
        return organizer.track_selection_key(self.source_index, self.track_type, self.track_id)


@dataclass
class DubRemuxPlan:
    reference_path: Path
    source_path: Path
    correction: dub_sync.SyncCorrection
    decisions: list[TrackDecision] = field(default_factory=list)

    @property
    def audio_delays(self) -> str:
        return self._delays("audio")

    @property
    def subtitle_delays(self) -> str:
        return self._delays("subtitles")

    def _delays(self, track_type: str) -> str:
        value = self.correction.mkvmerge_value
        return ", ".join(
            f"{decision.source_index}:{decision.track_id}:{value}"
            for decision in self.decisions
            if decision.source_index == DUB_SOURCE and decision.track_type == track_type and decision.include
        )

    @property
    def selection_overrides(self) -> dict[str, bool]:
        """Organizer selection overrides.

        Reference tracks and kept dub tracks are left to the Organizer's normal rules (empty
        subtitles, duplicates, profiles); only explicit exclusions and manual changes are forced.
        """
        overrides: dict[str, bool] = {}
        for decision in self.decisions:
            if decision.reason == "changed manually" or (decision.source_index == DUB_SOURCE and not decision.include):
                overrides[decision.selection_key] = decision.include
        return overrides

    def set_included(self, source_index: int, track_type: str, track_id: int, include: bool) -> None:
        for index, decision in enumerate(self.decisions):
            if (decision.source_index, decision.track_type, decision.track_id) == (source_index, track_type, track_id):
                self.decisions[index] = TrackDecision(
                    decision.source_index,
                    decision.track_id,
                    decision.track_type,
                    decision.language,
                    decision.name,
                    decision.codec,
                    include,
                    "changed manually",
                )
                return
        raise KeyError(f"No {track_type} track {track_id} in source {source_index}")


def _role_text(track: organizer.TrackInfo) -> str:
    return organizer.language_hint_search_text(track.original_name)


def _is_description(track: organizer.TrackInfo) -> bool:
    if organizer.track_property_enabled(track, "flag_visual_impaired", "visual_impaired"):
        return True
    return organizer.detect_audio_role(track) == "Audio Description"


def _is_commentary(track: organizer.TrackInfo) -> bool:
    return organizer.detect_audio_role(track) == "Commentary"


def _subtitle_kind(track: organizer.TrackInfo) -> str:
    text = _role_text(track)
    if organizer.subtitle_name_suggests_sing_along(track):
        return "singalong"
    if track.forced or organizer.track_property_enabled(track, "forced_track", "forced") or re.search(r"\bforced\b|\bforcad|\bforzad", text):
        return "forced"
    if organizer.track_property_enabled(track, "flag_hearing_impaired", "hearing_impaired") or re.search(
        r"\bsdh\b|\bcc\b|hearing impaired", text
    ):
        return "sdh"
    return "full"


# Codecs nearly every TV, phone, browser and streaming app can play or pass through.
COMPATIBLE_AUDIO_CODECS = ("E-AC-3 Atmos", "E-AC-3", "AC-3", "AAC")


def _is_compatible_audio(track: organizer.TrackInfo) -> bool:
    return organizer.audio_codec_label(track) in COMPATIBLE_AUDIO_CODECS


def _compatible_copies(
    reference_audio: Sequence[organizer.TrackInfo],
    source_audio: Sequence[organizer.TrackInfo],
    original_language: str,
) -> dict[int, str]:
    """Dub tracks worth keeping as a compatible copy, with the reason.

    When the remux has a language only in DTS/TrueHD/PCM/FLAC, many TVs and apps cannot play it.
    The best AC-3/E-AC-3/AAC dub track in that language is kept next to it.
    """

    def language_key(track: organizer.TrackInfo) -> str:
        base = organizer.base_language_code(track.language)
        return base if base == original_language else track.language

    remux_labels: dict[str, list[str]] = {}
    for track in reference_audio:
        if not _is_commentary(track) and not _is_description(track):
            remux_labels.setdefault(language_key(track), []).append(organizer.audio_codec_label(track) or track.codec)
    best: dict[str, organizer.TrackInfo] = {}
    for track in source_audio:
        key = language_key(track)
        labels = remux_labels.get(key)
        if not labels or any(label in COMPATIBLE_AUDIO_CODECS for label in labels):
            continue
        if _is_description(track) or _is_commentary(track) or not _is_compatible_audio(track):
            continue
        rank = (track.channels or 0, -COMPATIBLE_AUDIO_CODECS.index(organizer.audio_codec_label(track)), -track.order)
        current = best.get(key)
        if current is None or rank > (
            current.channels or 0,
            -COMPATIBLE_AUDIO_CODECS.index(organizer.audio_codec_label(current)),
            -current.order,
        ):
            best[key] = track
    return {
        track.id: f"compatible copy; the remux has only {' / '.join(dict.fromkeys(remux_labels[key]))}"
        for key, track in best.items()
    }


def _original_language(reference_audio: Sequence[organizer.TrackInfo]) -> str:
    main = next((track for track in reference_audio if track.default and not _is_commentary(track)), None)
    main = main or next((track for track in reference_audio if not _is_commentary(track)), None)
    return organizer.base_language_code(main.language) if main else ""


def plan_dub_remux(
    reference_path: Path,
    source_path: Path,
    correction: dub_sync.SyncCorrection,
    reference_metadata: dict[str, Any],
    source_metadata: dict[str, Any],
    *,
    keep_duplicate_languages: bool = False,
    keep_audio_description: bool = False,
    keep_compatible_copies: bool = True,
) -> DubRemuxPlan:
    reference_tracks = organizer.build_tracks(reference_metadata, REFERENCE_SOURCE, Path(reference_path))
    source_tracks = organizer.build_tracks(source_metadata, DUB_SOURCE, Path(source_path))
    organizer.apply_counterpart_language_variants([*reference_tracks, *source_tracks])
    for track in (*reference_tracks, *source_tracks):
        track.language = track.output_language
    reference_audio = [track for track in reference_tracks if track.type == "audio"]
    reference_subtitles = [track for track in reference_tracks if track.type == "subtitles"]
    reference_audio_languages = {track.language for track in reference_audio if not _is_commentary(track)}
    reference_subtitle_keys = {(track.language, _subtitle_kind(track)) for track in reference_subtitles}
    original_language = _original_language(reference_audio)
    compatible_copies = (
        _compatible_copies(reference_audio, [track for track in source_tracks if track.type == "audio"], original_language)
        if keep_compatible_copies
        else {}
    )

    plan = DubRemuxPlan(Path(reference_path), Path(source_path), correction)
    for track in reference_tracks:
        if track.type in {"video", "audio", "subtitles"}:
            plan.decisions.append(
                TrackDecision(
                    REFERENCE_SOURCE,
                    track.id,
                    track.type,
                    track.language,
                    track.original_name,
                    track.codec,
                    True,
                    "from the remux",
                )
            )

    for track in source_tracks:
        if track.type == "video":
            plan.decisions.append(
                TrackDecision(
                    DUB_SOURCE, track.id, "video", track.language, track.original_name, track.codec, False,
                    "video comes from the remux",
                )
            )
            continue
        if track.type == "audio":
            include, reason = True, "new language"
            base = organizer.base_language_code(track.language)
            if _is_description(track) and not keep_audio_description:
                include, reason = False, "audio description"
            elif _is_commentary(track):
                include, reason = False, "commentary"
            elif keep_duplicate_languages:
                pass
            elif track.id in compatible_copies:
                reason = compatible_copies[track.id]
            elif original_language and base == original_language:
                include, reason = False, "original language, the remux already has it"
            elif track.language in reference_audio_languages:
                include, reason = False, "the remux already has this language"
            plan.decisions.append(
                TrackDecision(DUB_SOURCE, track.id, "audio", track.language, track.original_name, track.codec, include, reason)
            )
            continue
        if track.type == "subtitles":
            include, reason = True, "new subtitle"
            if not keep_duplicate_languages and (track.language, _subtitle_kind(track)) in reference_subtitle_keys:
                include, reason = False, "the remux already has this subtitle"
            plan.decisions.append(
                TrackDecision(
                    DUB_SOURCE, track.id, "subtitles", track.language, track.original_name, track.codec, include, reason
                )
            )
    return plan


def apply_plan_to_args(args: argparse.Namespace, plan: DubRemuxPlan) -> argparse.Namespace:
    args.input_paths = [plan.reference_path, plan.source_path]
    args.path = plan.reference_path
    args.merge_inputs = True
    args.recursive = False
    args.audio_delays = plan.audio_delays
    args.subtitle_delays = plan.subtitle_delays
    args.track_selection_overrides = plan.selection_overrides
    args.track_order_overrides = list(getattr(args, "track_order_overrides", []) or [])
    return args


def default_organizer_args(argv: Sequence[str] | None = None) -> tuple[argparse.Namespace, Path | None]:
    config_defaults, config_path = organizer.config_defaults_from_argv(list(argv or []))
    parser = organizer.build_parser(config_defaults)
    return parser.parse_args(list(argv or [])), config_path


def plan_summary_lines(plan: DubRemuxPlan) -> list[str]:
    lines = [f"Sync applied to every dub track: {plan.correction.mkvmerge_value}"]
    for decision in plan.decisions:
        if decision.source_index != DUB_SOURCE or decision.track_type == "video":
            continue
        mark = "+" if decision.include else "-"
        label = decision.name or organizer.language_display_name(decision.language)
        lines.append(
            f"  {mark} {decision.track_type} {decision.track_id}: {label} [{decision.language}, {decision.codec}]"
            f" - {decision.reason}"
        )
    return lines


class DubRemuxError(RuntimeError):
    pass


@dataclass(frozen=True)
class PreviewTrack:
    """One track as the Organizer will write it (or leave it out) in the merged MKV."""

    source_index: int
    track_type: str
    track_id: int
    language: str
    name: str
    original_name: str
    codec: str
    include: bool
    default: bool = False
    forced: bool = False
    flags: tuple[str, ...] = ()
    reason: str = ""
    position: int | None = None

    @property
    def key(self) -> tuple[int, str, int]:
        return (self.source_index, self.track_type, self.track_id)


@dataclass
class DubRemuxPreview:
    tracks: list[PreviewTrack]
    output_path: Path | None = None
    command_text: str = ""

    @property
    def kept(self) -> list[PreviewTrack]:
        return [track for track in self.tracks if track.include]


ROLE_FLAGS = {"sdh": "SDH", "commentary": "Commentary", "singalong": "Sing-along"}
TYPE_ORDER = {"video": 0, "audio": 1, "subtitles": 2}


def configure_output(args: argparse.Namespace, output_dir: Path | None) -> argparse.Namespace:
    """Write the merged MKV to output_dir (default: the Organizer's _sorted folder) with no suffix."""
    args.output_dir = output_dir
    args.output_suffix = ""
    args.skip_existing = False
    return args


def track_order_from_command(command: Sequence[str]) -> dict[tuple[int, int], int]:
    order: dict[tuple[int, int], int] = {}
    for index, value in enumerate(command[:-1]):
        if value == "--track-order":
            for position, item in enumerate(str(command[index + 1]).split(",")):
                source, _, track = item.partition(":")
                if source.strip().isdigit() and track.strip().isdigit():
                    order[(int(source), int(track))] = position
    return order


def _organizer_drop_reason(data: dict[str, Any]) -> str:
    if data.get("duplicate_of_id") is not None and data.get("duplicate_reason"):
        return f"duplicate ({data['duplicate_reason']})"
    if data.get("role") == "empty":
        return "empty subtitle"
    if data.get("type") == "video" and data.get("source_index"):
        return "video comes from the remux"
    reason = data.get("duplicate_reason") or data.get("probable_duplicate_reason") or data.get("role_reason")
    return str(reason or "left out by the Organizer rules")


def preview_from_report(plan: DubRemuxPlan, report: dict[str, Any]) -> DubRemuxPreview:
    decisions = {
        (decision.source_index, decision.track_type, decision.track_id): decision for decision in plan.decisions
    }
    order = track_order_from_command(report.get("command") or [])
    tracks: list[PreviewTrack] = []
    for track_type in ("video", "audio", "subtitles"):
        for data in (report.get("tracks") or {}).get(track_type, []):
            source_index = int(data.get("source_index") or 0)
            track_id = int(data["id"])
            decision = decisions.get((source_index, track_type, track_id))
            include = not data.get("drop")
            if include:
                reason = decision.reason if decision else ""
            elif decision is not None and not decision.include:
                reason = decision.reason
            else:
                reason = _organizer_drop_reason(data)
            flags: list[str] = []
            if include:
                if data.get("default"):
                    flags.append("Default")
                if data.get("forced"):
                    flags.append("Forced")
                role_flag = ROLE_FLAGS.get(str(data.get("role") or ""))
                if role_flag:
                    flags.append(role_flag)
                elif track_type == "audio" and re.search(
                    r"\bcommentar", f"{data.get('name') or ''} {data.get('original_name') or ''}".lower()
                ):
                    flags.append("Commentary")
            tracks.append(
                PreviewTrack(
                    source_index=source_index,
                    track_type=track_type,
                    track_id=track_id,
                    language=str(data.get("output_language") or data.get("input_language") or ""),
                    name=str(data.get("original_name") or "") if track_type == "video" else str(data.get("name") or ""),
                    original_name=str(data.get("original_name") or ""),
                    codec=str(data.get("codec") or ""),
                    include=include,
                    default=bool(data.get("default")) and include,
                    forced=bool(data.get("forced")) and include,
                    flags=tuple(flags),
                    reason=reason,
                    position=order.get((source_index, track_id)) if include else None,
                )
            )
    tracks.sort(
        key=lambda item: (
            0 if item.include else 1,
            item.position if item.position is not None else 10_000,
            TYPE_ORDER.get(item.track_type, 9),
            item.source_index,
            item.track_id,
        )
    )
    output = report.get("output")
    return DubRemuxPreview(tracks, Path(output) if output else None, str(report.get("command_text") or ""))


def preview_dub_remux(
    plan: DubRemuxPlan,
    args: argparse.Namespace,
    config_path: Path | None,
    event_callback: Callable[[organizer.BatchRunEvent], None] | None = None,
    cancel_callback: Callable[[], bool] | None = None,
) -> DubRemuxPreview:
    """Dry-run the Organizer on the merge to get the final names, flags, order and drops."""
    args = copy.copy(args)
    args.dry_run = True
    args.skip_existing = False
    args.report = False
    args.report_dir = None
    result = run_dub_remux(plan, args, config_path, event_callback=event_callback, cancel_callback=cancel_callback)
    if result.cancelled:
        raise organizer.OrganizerCancelled("Preview cancelled.")
    report = result.reports[0] if result.reports else {}
    if result.failures or report.get("status") not in {"dry-run"}:
        raise DubRemuxError(str(report.get("message") or "The Organizer could not plan this merge."))
    return preview_from_report(plan, report)


def preview_lines(preview: DubRemuxPreview) -> list[str]:
    lines = ["Final MKV:"]
    for track in preview.tracks:
        source = "remux" if track.source_index == REFERENCE_SOURCE else "dubs"
        flags = f" [{', '.join(track.flags)}]" if track.flags else ""
        if track.include:
            position = (track.position + 1) if track.position is not None else "?"
            name = track.name or track.codec
            lines.append(f"  {position:>3}. {track.track_type:<9} {name}{flags} ({source} #{track.track_id})")
        else:
            label = track.original_name or organizer.language_display_name(track.language)
            lines.append(f"    - {track.track_type:<9} {label} ({source} #{track.track_id}) left out: {track.reason}")
    return lines


def run_dub_remux(
    plan: DubRemuxPlan,
    args: argparse.Namespace,
    config_path: Path | None,
    event_callback: Callable[[organizer.BatchRunEvent], None] | None = None,
    cancel_callback: Callable[[], bool] | None = None,
) -> organizer.BatchRunResult:
    apply_plan_to_args(args, plan)
    context = organizer.prepare_batch_run(args, config_path)
    return organizer.run_batch(context, event_callback=event_callback, cancel_callback=cancel_callback)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Synchronise a dub source with a reference remux and merge them into one MKV."
    )
    parser.add_argument("reference", type=Path, help="Reference remux (video, original audio, subtitles).")
    parser.add_argument("source", type=Path, help="File with the dub audio tracks.")
    parser.add_argument("--analyze-only", action="store_true", help="Only print the sync analysis and track plan.")
    parser.add_argument("--dry-run", action="store_true", help="Plan the merged remux without writing it.")
    parser.add_argument("--force", action="store_true", help="Remux even when confidence is low.")
    parser.add_argument("--overwrite", action="store_true", help="Replace the merged MKV if it already exists.")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--keep-duplicate-languages", action="store_true")
    parser.add_argument("--keep-audio-description", action="store_true")
    parser.add_argument(
        "--no-compatible-copy",
        action="store_true",
        help="Do not keep an AC-3/E-AC-3/AAC dub track for languages the remux has only in DTS/TrueHD.",
    )
    parser.add_argument("--points", type=int, default=36, help="Number of fine sampling points.")
    options = parser.parse_args(argv)

    try:
        result = dub_sync.analyze(
            dub_sync.DubSyncSettings(options.reference, options.source, probe_count=options.points),
            event_callback=print,
        )
    except dub_sync.core.AudioSyncError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    print()
    for line in dub_sync.summary_lines(result):
        print(line)
    if result.correction is None:
        return 1

    args, config_path = default_organizer_args()
    if options.output_dir:
        args.output_dir = options.output_dir
    args.dry_run = bool(options.dry_run)
    if options.overwrite:
        args.overwrite = True
        args.skip_existing = False
    mkvmerge = organizer.resolve_tool_path(
        args.mkvmerge, "mkvmerge", "MKVMERGE", organizer.common_mkvtoolnix_paths("mkvmerge.exe")
    )
    if not mkvmerge:
        print("Error: mkvmerge was not found.", file=sys.stderr)
        return 2
    plan = plan_dub_remux(
        options.reference,
        options.source,
        result.correction,
        organizer.load_metadata(mkvmerge, options.reference),
        organizer.load_metadata(mkvmerge, options.source),
        keep_duplicate_languages=options.keep_duplicate_languages,
        keep_audio_description=options.keep_audio_description,
        keep_compatible_copies=not options.no_compatible_copy,
    )
    print()
    for line in plan_summary_lines(plan):
        print(line)
    if options.analyze_only:
        try:
            preview = preview_dub_remux(plan, args, config_path)
        except (DubRemuxError, organizer.OrganizerError) as error:
            print(f"\nCould not preview the final MKV: {error}", file=sys.stderr)
            return 2
        print()
        for line in preview_lines(preview):
            print(line)
        return 0 if result.usable else 1
    if not result.usable and not options.force:
        print("\nConfidence is too low to remux automatically. Re-run with --force to remux anyway.")
        return 1

    print()
    outcome = run_dub_remux(plan, args, config_path)
    return 1 if outcome.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
