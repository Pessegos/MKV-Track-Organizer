"""Turn a dub sync analysis into one merged Organizer remux.

The reference remux supplies video, its own audio, subtitles and chapters. The
dub source contributes the extra languages, every track shifted with the same
mkvmerge ``--sync`` correction. Tracks from the dub source that the reference
already has (normally the original-language audio) and audio description are
left out by default; the caller can change any decision before running.
"""

from __future__ import annotations

import argparse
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
    if track.forced or organizer.track_property_enabled(track, "forced_track", "forced") or re.search(r"\bforced\b|\bforcad|\bforzad", text):
        return "forced"
    if organizer.track_property_enabled(track, "flag_hearing_impaired", "hearing_impaired") or re.search(
        r"\bsdh\b|\bcc\b|hearing impaired", text
    ):
        return "sdh"
    return "full"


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
) -> DubRemuxPlan:
    reference_tracks = organizer.build_tracks(reference_metadata, REFERENCE_SOURCE, Path(reference_path))
    source_tracks = organizer.build_tracks(source_metadata, DUB_SOURCE, Path(source_path))
    reference_audio = [track for track in reference_tracks if track.type == "audio"]
    reference_subtitles = [track for track in reference_tracks if track.type == "subtitles"]
    reference_audio_languages = {track.language for track in reference_audio if not _is_commentary(track)}
    reference_subtitle_keys = {(track.language, _subtitle_kind(track)) for track in reference_subtitles}
    original_language = _original_language(reference_audio)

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
                    "from the reference remux",
                )
            )

    for track in source_tracks:
        if track.type == "video":
            plan.decisions.append(
                TrackDecision(
                    DUB_SOURCE, track.id, "video", track.language, track.original_name, track.codec, False,
                    "video comes from the reference remux",
                )
            )
            continue
        if track.type == "audio":
            include, reason = True, "dub"
            base = organizer.base_language_code(track.language)
            if _is_description(track) and not keep_audio_description:
                include, reason = False, "audio description"
            elif _is_commentary(track):
                include, reason = False, "commentary from the dub source"
            elif not keep_duplicate_languages and original_language and base == original_language:
                include, reason = False, "original language is already in the reference"
            elif not keep_duplicate_languages and track.language in reference_audio_languages:
                include, reason = False, "same language is already in the reference"
            plan.decisions.append(
                TrackDecision(DUB_SOURCE, track.id, "audio", track.language, track.original_name, track.codec, include, reason)
            )
            continue
        if track.type == "subtitles":
            include, reason = True, "subtitle from the dub source"
            if not keep_duplicate_languages and (track.language, _subtitle_kind(track)) in reference_subtitle_keys:
                include, reason = False, "same subtitle is already in the reference"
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
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--keep-duplicate-languages", action="store_true")
    parser.add_argument("--keep-audio-description", action="store_true")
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
    args.dry_run = bool(options.dry_run or options.analyze_only)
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
    )
    print()
    for line in plan_summary_lines(plan):
        print(line)
    if options.analyze_only:
        return 0 if result.usable else 1
    if not result.usable and not options.force:
        print("\nConfidence is too low to remux automatically. Re-run with --force to remux anyway.")
        return 1

    print()
    outcome = run_dub_remux(plan, args, config_path)
    return 1 if outcome.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
