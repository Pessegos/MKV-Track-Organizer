"""Sync Dubs page: the guided remux + dub source workflow.

Three steps on one screen: pick the remux and the dub source, check the
automatic sync analysis, review the tracks, then create one merged MKV.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QPointF, QRectF, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import dub_remux
import dub_sync
import mkv_track_organizer as organizer


MATROSKA_FILTER = "Matroska files (*.mkv *.mka *.mks);;All files (*)"

CONFIDENCE_TEXT = {
    "high": "Reliable",
    "medium": "Check before use",
    "low": "Not reliable",
}

DEFAULT_COLORS = {
    "panel": "#171d24",
    "field": "#0d1117",
    "text": "#e5e7eb",
    "muted": "#a7b0bd",
    "border": "#303946",
    "grid": "#2a3340",
    "primary": "#2f81f7",
    "good": "#2fb170",
    "warn": "#e3a008",
    "bad": "#f05252",
    "weak": "#6b7280",
}


# ---------------------------------------------------------------------------
# Formatting helpers (pure, unit tested)
# ---------------------------------------------------------------------------


def format_duration(seconds: float | None) -> str:
    if not seconds:
        return "unknown length"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{secs:02d}s"


def format_clock(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def stream_caption(stream: dub_sync.StreamInfo) -> str:
    language = organizer.language_display_name(dub_sync.language_base(stream.language) or "und")
    title = stream.title.strip()
    codec = stream.codec.upper().replace("EAC3", "E-AC-3").replace("AC3", "AC-3")
    if title and language.lower() not in title.lower():
        return f"{title} ({language}, {codec})"
    return f"{title or language} ({codec})"


def format_fps(media: dub_sync.MediaInfo) -> str:
    if not media.video_fps:
        return "no video"
    label = dub_sync.nearest_frame_rate_label(media.video_fps)
    return f"{label or f'{float(media.video_fps):.3f}'} fps video"


def describe_media(media: dub_sync.MediaInfo) -> str:
    languages: list[str] = []
    for stream in media.audio:
        code = stream.language or "und"
        if code not in languages:
            languages.append(code)
    shown = ", ".join(languages[:8]) + (", ..." if len(languages) > 8 else "")
    parts = [
        format_fps(media),
        format_duration(media.duration_seconds),
        f"{len(media.audio)} audio ({shown})" if media.audio else "no audio",
        f"{media.subtitle_count} subtitles",
    ]
    return " · ".join(parts)


def describe_offset(result: dub_sync.DubSyncResult) -> str:
    if result.model is None:
        return "-"
    offset_ms = result.model.intercept_seconds * 1000.0
    direction = "late" if offset_ms > 0 else "early"
    return f"Dubs {abs(offset_ms):.0f} ms {direction}"


def describe_speed(result: dub_sync.DubSyncResult) -> str:
    model = result.model
    if model is None:
        return "-"
    if model.snapped is not None and model.snapped.is_identity:
        return "Same frame rate"
    if model.snapped is not None:
        return f"{model.snapped.source_fps} → {model.snapped.reference_fps} fps"
    return f"Speed {dub_sync.format_ratio_ppm(model.ratio)}"


def describe_agreement(result: dub_sync.DubSyncResult) -> str:
    return (
        f"{result.matched_probes} of {result.covered_probes} points agree, "
        f"95% within ±{result.residual_p95_ms:.1f} ms"
    )


def default_output_path(reference: Path, source: Path | None, output_dir: Path | None = None) -> Path:
    inputs = [reference] + ([source] if source else [])
    return organizer.merge_output_path_for(inputs, output_dir=output_dir, output_suffix="")


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------


class ProbeWorker(QObject):
    completed = Signal(object, object)
    failed = Signal(str)

    def __init__(self, reference: Path, source: Path) -> None:
        super().__init__()
        self.reference = reference
        self.source = source

    @Slot()
    def run(self) -> None:
        try:
            self.completed.emit(dub_sync.probe_media(self.reference), dub_sync.probe_media(self.source))
        except Exception as error:  # noqa: BLE001 - reported to the user
            self.failed.emit(str(error))


class _OrganizerEvents:
    """Forward Organizer batch events to a worker's log/progress signals."""

    log: Signal
    progress: Signal

    def _event(self, event: organizer.BatchRunEvent) -> None:
        if event.message:
            self.log.emit(event.message)
        if event.steps:
            self.progress.emit(event.step, event.steps)


class AnalysisWorker(_OrganizerEvents, QObject):
    log = Signal(str)
    stage = Signal(str)
    progress = Signal(int, int)
    completed = Signal(object, object, object)
    failed = Signal(str)

    def __init__(
        self,
        settings: dub_sync.DubSyncSettings,
        mkvmerge: Path | None,
        args=None,
        config_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.mkvmerge = mkvmerge
        self.args = args
        self.config_path = config_path
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        try:
            result = dub_sync.analyze(
                self.settings,
                event_callback=self.log.emit,
                progress_callback=self.progress.emit,
                cancel_callback=lambda: self._cancelled,
            )
            plan = None
            if result.correction is not None and self.mkvmerge:
                plan = dub_remux.plan_dub_remux(
                    self.settings.reference_path,
                    self.settings.source_path,
                    result.correction,
                    organizer.load_metadata(self.mkvmerge, self.settings.reference_path),
                    organizer.load_metadata(self.mkvmerge, self.settings.source_path),
                )
            preview = None
            if plan is not None and self.args is not None:
                self.stage.emit("Preparing the final track list…")
                self.progress.emit(0, 0)
                try:
                    preview = dub_remux.preview_dub_remux(
                        plan,
                        self.args,
                        self.config_path,
                        event_callback=self._event,
                        cancel_callback=lambda: self._cancelled,
                    )
                except organizer.OrganizerCancelled:
                    raise
                except Exception as error:  # noqa: BLE001 - the sync result is still useful
                    self.log.emit(f"Could not preview the final track list: {error}")
            self.completed.emit(result, plan, preview)
        except (dub_sync.core.AudioSyncCancelled, organizer.OrganizerCancelled):
            self.failed.emit("Analysis cancelled.")
        except Exception as error:  # noqa: BLE001 - reported to the user
            self.failed.emit(f"{error}\n\n{traceback.format_exc()}" if not isinstance(error, dub_sync.core.AudioSyncError) else str(error))


class PreviewWorker(_OrganizerEvents, QObject):
    log = Signal(str)
    progress = Signal(int, int)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, plan: dub_remux.DubRemuxPlan, args, config_path: Path | None) -> None:
        super().__init__()
        self.plan = plan
        self.args = args
        self.config_path = config_path
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        try:
            self.completed.emit(
                dub_remux.preview_dub_remux(
                    self.plan,
                    self.args,
                    self.config_path,
                    event_callback=self._event,
                    cancel_callback=lambda: self._cancelled,
                )
            )
        except organizer.OrganizerCancelled:
            self.failed.emit("Cancelled.")
        except Exception as error:  # noqa: BLE001 - reported to the user
            self.failed.emit(f"Could not preview the final track list: {error}")


class RemuxWorker(_OrganizerEvents, QObject):
    log = Signal(str)
    progress = Signal(int, int)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, plan: dub_remux.DubRemuxPlan, args, config_path: Path | None) -> None:
        super().__init__()
        self.plan = plan
        self.args = args
        self.config_path = config_path
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        try:
            result = dub_remux.run_dub_remux(
                self.plan,
                self.args,
                self.config_path,
                event_callback=self._event,
                cancel_callback=lambda: self._cancelled,
            )
            self.completed.emit(result)
        except Exception as error:  # noqa: BLE001 - reported to the user
            self.failed.emit(f"{error}\n\n{traceback.format_exc()}")


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------


class SyncChart(QWidget):
    """Residual of every sampled point against the chosen correction, over the film."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.result: dub_sync.DubSyncResult | None = None
        self.colors = dict(DEFAULT_COLORS)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def set_result(self, result: dub_sync.DubSyncResult | None) -> None:
        self.result = result
        self.update()

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors.update(colors)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        colors = {key: QColor(value) for key, value in self.colors.items()}
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(colors["border"], 1))
        painter.setBrush(colors["field"])
        painter.drawRoundedRect(rect, 6, 6)

        plot = rect.adjusted(52, 14, -14, -26)
        result = self.result
        painter.setFont(QFont(self.font().family(), 8))
        if result is None or not result.probes:
            painter.setPen(colors["muted"])
            painter.drawText(rect, Qt.AlignCenter, "The sync check will appear here")
            return

        duration = result.reference.duration_seconds or max(probe.reference_seconds for probe in result.probes)
        start = max(0.0, result.reference.start_seconds)
        matches = [abs(probe.residual_seconds) * 1000 for probe in result.probes if probe.status == "match"]
        limit = max(5.0, min(250.0, (max(matches) if matches else 10.0) * 2.5))

        def x_of(seconds: float) -> float:
            return plot.left() + (seconds - start) / max(duration, 1.0) * plot.width()

        def y_of(ms: float) -> float:
            clamped = max(-limit, min(limit, ms))
            return plot.center().y() - clamped / limit * (plot.height() / 2)

        for zone in result.zones:
            color = QColor(colors["warn"] if zone.kind != "unclear" else colors["weak"])
            color.setAlpha(45)
            painter.fillRect(QRectF(x_of(zone.start_seconds), plot.top(), max(2.0, x_of(zone.end_seconds) - x_of(zone.start_seconds)), plot.height()), color)

        painter.setPen(QPen(colors["grid"], 1, Qt.DashLine))
        for fraction in (0.25, 0.5, 0.75):
            x = plot.left() + plot.width() * fraction
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setPen(QPen(colors["border"], 1))
        painter.drawLine(QPointF(plot.left(), plot.center().y()), QPointF(plot.right(), plot.center().y()))

        painter.setPen(colors["muted"])
        label_rect = QRectF(rect.left() + 4, 0, 44, 14)
        for value in (limit, 0.0, -limit):
            label_rect.moveCenter(QPointF(rect.left() + 26, y_of(value)))
            painter.drawText(label_rect, Qt.AlignRight | Qt.AlignVCenter, f"{value:+.0f} ms" if value else "0")
        for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
            seconds = start + duration * fraction
            text = format_clock(seconds)
            x = plot.left() + plot.width() * fraction
            if fraction == 0.0:
                text_rect, align = QRectF(x, plot.bottom() + 6, 80, 14), Qt.AlignLeft
            elif fraction == 1.0:
                text_rect, align = QRectF(x - 80, plot.bottom() + 6, 80, 14), Qt.AlignRight
            else:
                text_rect, align = QRectF(x - 40, plot.bottom() + 6, 80, 14), Qt.AlignHCenter
            painter.drawText(text_rect, align | Qt.AlignVCenter, text)

        status_color = {"match": colors["good"], "outlier": colors["warn"], "weak": colors["weak"]}
        for probe in result.probes:
            if probe.status == "uncovered":
                continue
            color = status_color.get(probe.status, colors["weak"])
            ms = probe.residual_seconds * 1000.0
            point = QPointF(x_of(probe.reference_seconds), y_of(ms))
            painter.setPen(QPen(color.darker(130), 1))
            painter.setBrush(QBrush(color))
            if abs(ms) > limit:
                path = QPainterPath()
                direction = -1 if ms > 0 else 1
                path.moveTo(point.x(), point.y() + direction * 1)
                path.lineTo(point.x() - 5, point.y() + direction * 9)
                path.lineTo(point.x() + 5, point.y() + direction * 9)
                path.closeSubpath()
                painter.drawPath(path)
            else:
                radius = 4.0 if probe.status == "match" else 3.5
                painter.drawEllipse(point, radius, radius)


class FileRow(QWidget):
    changed = Signal()

    def __init__(self, title: str, hint: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(2)
        self.title = QLabel(title)
        self.title.setObjectName("fieldTitle")
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(hint)
        self.edit.setClearButtonEnabled(True)
        self.browse = QPushButton("Browse…")
        self.info = QLabel("")
        self.info.setObjectName("mutedLabel")
        self.info.setWordWrap(True)
        layout.addWidget(self.title, 0, 0, 1, 2)
        layout.addWidget(self.edit, 1, 0)
        layout.addWidget(self.browse, 1, 1)
        layout.addWidget(self.info, 2, 0, 1, 2)
        layout.setColumnStretch(0, 1)
        self.browse.clicked.connect(self._browse)
        self.edit.editingFinished.connect(self.changed.emit)
        self.edit.textChanged.connect(lambda _text: self.info.setText(""))

    def path(self) -> Path | None:
        text = self.edit.text().strip().strip('"')
        return Path(text) if text else None

    def set_path(self, path: Path | str) -> None:
        self.edit.setText(str(path))
        self.changed.emit()

    def _browse(self) -> None:
        start = str(self.path().parent) if self.path() else ""
        selected, _filter = QFileDialog.getOpenFileName(self, self.title.text(), start, MATROSKA_FILTER)
        if selected:
            self.set_path(selected)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        urls = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if urls:
            self.set_path(urls[0])
            event.acceptProposedAction()


def card(title: str, step: str) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 16)
    layout.setSpacing(10)
    header = QHBoxLayout()
    header.setSpacing(10)
    badge = QLabel(step)
    badge.setObjectName("stepBadge")
    badge.setAlignment(Qt.AlignCenter)
    badge.setFixedSize(24, 24)
    label = QLabel(title)
    label.setObjectName("cardTitle")
    header.addWidget(badge)
    header.addWidget(label)
    header.addStretch(1)
    layout.addLayout(header)
    return frame, layout


def metric(caption: str) -> tuple[QWidget, QLabel]:
    widget = QWidget()
    widget.setObjectName("metric")
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    value = QLabel("-")
    value.setObjectName("metricValue")
    label = QLabel(caption)
    label.setObjectName("mutedLabel")
    layout.addWidget(value)
    layout.addWidget(label)
    return widget, value


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@dataclass
class PageServices:
    """What the page needs from the main window."""

    organizer_args: Callable[[], tuple[object, Path | None]]
    other_task_running: Callable[[], bool] = lambda: False
    status: Callable[[str], None] = lambda _message: None


TRACK_COLUMNS = ["Keep", "From", "Type", "Language", "Name", "Flags", "Codec", "Why"]


class DubSyncPage(QWidget):
    busy_changed = Signal(bool)

    def __init__(self, services: PageServices, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.services = services
        self.reference_media: dub_sync.MediaInfo | None = None
        self.source_media: dub_sync.MediaInfo | None = None
        self.result: dub_sync.DubSyncResult | None = None
        self.plan: dub_remux.DubRemuxPlan | None = None
        self.preview: dub_remux.DubRemuxPreview | None = None
        self.output_path: Path | None = None
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(700)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._thread: QThread | None = None
        self._worker: QObject | None = None
        self._populating_tracks = False
        self._build()
        self._refresh_state()

    # -- layout ---------------------------------------------------------------

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        body.setObjectName("pageBody")
        scroll.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(14)

        title = QLabel("Sync dubs")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Add your remux and a file with dubbed audio. The app measures the delay and any frame-rate "
            "difference, shows how reliable that is, and builds one MKV with everything in order."
        )
        subtitle.setObjectName("mutedLabel")
        subtitle.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(subtitle)

        # Step 1 ---------------------------------------------------------------
        files_card, files = card("Files", "1")
        self.reference_row = FileRow("Remux", "Drop the remux here (video, original audio, subtitles)")
        self.source_row = FileRow("Dubs", "Drop the file with the dubbed audio tracks here")
        files.addWidget(self.reference_row)
        files.addWidget(self.source_row)
        output_line = QHBoxLayout()
        self.output_label = QLabel("Output: choose the files first")
        self.output_label.setObjectName("mutedLabel")
        self.output_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.output_button = QPushButton("Change folder…")
        output_line.addWidget(self.output_label, 1)
        output_line.addWidget(self.output_button)
        files.addLayout(output_line)
        actions = QHBoxLayout()
        actions.addStretch(1)
        self.analyze_button = QPushButton("Check sync")
        self.analyze_button.setObjectName("primaryButton")
        self.analyze_button.setMinimumWidth(160)
        actions.addWidget(self.analyze_button)
        files.addLayout(actions)
        root.addWidget(files_card)

        # Step 2 ---------------------------------------------------------------
        sync_card, sync = card("Sync check", "2")
        verdict_row = QHBoxLayout()
        verdict_row.setSpacing(18)
        self.verdict = QLabel("Not checked yet")
        self.verdict.setObjectName("verdictPending")
        self.verdict.setAlignment(Qt.AlignCenter)
        self.verdict.setMinimumWidth(170)
        verdict_row.addWidget(self.verdict)
        offset_widget, self.offset_value = metric("delay at the start")
        speed_widget, self.speed_value = metric("frame rate")
        agreement_widget, self.agreement_value = metric("agreement across the film")
        verdict_row.addWidget(offset_widget)
        verdict_row.addWidget(speed_widget)
        verdict_row.addWidget(agreement_widget, 1)
        sync.addLayout(verdict_row)
        self.chart = SyncChart()
        sync.addWidget(self.chart)
        self.details = QLabel("")
        self.details.setObjectName("detailsLabel")
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.RichText)
        sync.addWidget(self.details)
        root.addWidget(sync_card)

        # Step 3 ---------------------------------------------------------------
        tracks_card, tracks = card("Tracks in the new MKV", "3")
        self.tracks_hint = QLabel(
            "The tracks in the order, names and flags the new MKV will have. Dubs the remux does not have "
            "are added and shifted by the sync correction; tracks left out are listed at the end. "
            "Tick or untick anything you want to change."
        )
        self.tracks_hint.setObjectName("mutedLabel")
        self.tracks_hint.setWordWrap(True)
        tracks.addWidget(self.tracks_hint)
        self.tracks_table = QTableWidget(0, len(TRACK_COLUMNS))
        self.tracks_table.setHorizontalHeaderLabels(TRACK_COLUMNS)
        self.tracks_table.verticalHeader().setVisible(False)
        self.tracks_table.setAlternatingRowColors(True)
        self.tracks_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tracks_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tracks_table.setMinimumHeight(220)
        header = self.tracks_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        tracks.addWidget(self.tracks_table)
        root.addWidget(tracks_card, 1)

        # Footer ---------------------------------------------------------------
        footer = QFrame()
        footer.setObjectName("card")
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(16, 12, 16, 12)
        run_row = QHBoxLayout()
        self.status_label = QLabel("Choose the remux and the dubs to start.")
        self.status_label.setWordWrap(True)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("dangerButton")
        self.create_button = QPushButton("Create MKV")
        self.create_button.setObjectName("primaryButton")
        self.create_button.setMinimumWidth(160)
        run_row.addWidget(self.status_label, 1)
        run_row.addWidget(self.cancel_button)
        run_row.addWidget(self.create_button)
        footer_layout.addLayout(run_row)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(8)
        footer_layout.addWidget(self.progress)
        self.log_toggle = QToolButton()
        self.log_toggle.setText("Show details")
        self.log_toggle.setCheckable(True)
        self.log_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.log_toggle.setArrowType(Qt.RightArrow)
        footer_layout.addWidget(self.log_toggle, 0, Qt.AlignLeft)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(160)
        self.log.setVisible(False)
        footer_layout.addWidget(self.log)
        root.addWidget(footer)

        self.reference_row.changed.connect(self._files_changed)
        self.source_row.changed.connect(self._files_changed)
        self.output_button.clicked.connect(self._choose_output_folder)
        self.analyze_button.clicked.connect(self.start_analysis)
        self.create_button.clicked.connect(self.start_remux)
        self.cancel_button.clicked.connect(self.cancel)
        self.log_toggle.toggled.connect(self._toggle_log)
        self.tracks_table.itemChanged.connect(self._track_item_changed)

    # -- state ------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    def _refresh_state(self) -> None:
        busy = self.busy
        files_ready = self.reference_media is not None and self.source_media is not None
        self.analyze_button.setEnabled(files_ready and not busy)
        self.create_button.setEnabled(self.plan is not None and not busy)
        self.cancel_button.setVisible(busy)
        self.reference_row.setEnabled(not busy)
        self.source_row.setEnabled(not busy)
        self.output_button.setEnabled(not busy and self.reference_row.path() is not None)
        self.tracks_table.setEnabled(not busy)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.services.status(message)

    def _append_log(self, message: str) -> None:
        self.log.appendPlainText(message)

    def _toggle_log(self, visible: bool) -> None:
        self.log.setVisible(visible)
        self.log_toggle.setArrowType(Qt.DownArrow if visible else Qt.RightArrow)
        self.log_toggle.setText("Hide details" if visible else "Show details")

    def set_chart_colors(self, colors: dict[str, str]) -> None:
        self.chart.set_colors(colors)

    # -- step 1 -------------------------------------------------------------

    def set_files(self, reference: Path, source: Path) -> None:
        self.reference_row.edit.setText(str(reference))
        self.source_row.edit.setText(str(source))
        self._files_changed()

    def _files_changed(self) -> None:
        self._clear_result()
        self.reference_media = None
        self.source_media = None
        reference = self.reference_row.path()
        source = self.source_row.path()
        if reference:
            folder = self.output_path.parent if self.output_path and self._custom_output else None
            self.output_path = default_output_path(reference, source, folder)
            self.output_label.setText(f"Output: {self.output_path}")
        if not reference or not source:
            self._set_status("Choose the remux and the dubs to start.")
            self._refresh_state()
            return
        missing = [path for path in (reference, source) if not path.is_file()]
        if missing:
            self._set_status(f"File not found: {missing[0]}")
            self._refresh_state()
            return
        if reference.resolve() == source.resolve():
            self._set_status("The remux and the dubs must be different files.")
            self._refresh_state()
            return
        self._set_status("Reading files…")
        self._start(ProbeWorker(reference, source), self._probe_completed, self._probe_failed)

    _custom_output = False

    def _choose_output_folder(self) -> None:
        start = str(self.output_path.parent) if self.output_path else ""
        folder = QFileDialog.getExistingDirectory(self, "Output folder", start)
        if folder and self.reference_row.path():
            self._custom_output = True
            self.output_path = default_output_path(self.reference_row.path(), self.source_row.path(), Path(folder))
            self.output_label.setText(f"Output: {self.output_path}")

    @Slot(object, object)
    def _probe_completed(self, reference: dub_sync.MediaInfo, source: dub_sync.MediaInfo) -> None:
        self.reference_media = reference
        self.source_media = source
        self.reference_row.info.setText(describe_media(reference))
        self.source_row.info.setText(describe_media(source))
        if not reference.video_fps:
            self._set_status("The remux has no video track. Pick the remux as the first file.")
        elif not source.audio:
            self._set_status("The dubs file has no audio tracks.")
        else:
            self._set_status("Ready. Press Check sync.")

    @Slot(str)
    def _probe_failed(self, message: str) -> None:
        self._set_status(f"Could not read the files: {message}")

    # -- step 2 -------------------------------------------------------------

    def _clear_result(self) -> None:
        self.result = None
        self.plan = None
        self.preview = None
        self._preview_timer.stop()
        self.chart.set_result(None)
        self.verdict.setText("Not checked yet")
        self._set_verdict_style("verdictPending")
        for label in (self.offset_value, self.speed_value, self.agreement_value):
            label.setText("-")
        self.details.setText("")
        self._populating_tracks = True
        self.tracks_table.setRowCount(0)
        self._populating_tracks = False

    def _set_verdict_style(self, name: str) -> None:
        self.verdict.setObjectName(name)
        self.verdict.style().unpolish(self.verdict)
        self.verdict.style().polish(self.verdict)

    def start_analysis(self) -> None:
        if self.busy or self.reference_media is None or self.source_media is None:
            return
        if self.services.other_task_running():
            QMessageBox.information(self, "Another task is running", "Wait for the current task to finish first.")
            return
        args, _config = self.services.organizer_args()
        mkvmerge = organizer.resolve_tool_path(
            getattr(args, "mkvmerge", None), "mkvmerge", "MKVMERGE", organizer.common_mkvtoolnix_paths("mkvmerge.exe")
        )
        if not mkvmerge:
            QMessageBox.warning(self, "MKVToolNix not found", "Install MKVToolNix or set its path in Settings first.")
            return
        self._clear_result()
        self.log.clear()
        self.progress.setRange(0, 0)
        self._set_status("Checking sync across the film…")
        settings = dub_sync.DubSyncSettings(self.reference_media.path, self.source_media.path)
        args, config_path = self._organizer_args()
        worker = AnalysisWorker(settings, mkvmerge, args, config_path)
        worker.log.connect(self._append_log)
        worker.stage.connect(self._set_status)
        worker.progress.connect(self._progress)
        self._start(worker, self._analysis_completed, self._task_failed)

    def _organizer_args(self, dry_run: bool = True):
        """Organizer settings for this merge: the user's defaults plus this page's output folder."""
        args, config_path = self.services.organizer_args()
        if args is None:
            return None, config_path
        args.dry_run = dry_run
        dub_remux.configure_output(args, self.output_path.parent if self.output_path else None)
        return args, config_path

    @Slot(int, int)
    def _progress(self, value: int, total: int) -> None:
        if total <= 0:
            self.progress.setRange(0, 0)
            return
        self.progress.setRange(0, total)
        self.progress.setValue(value)

    @Slot(object, object, object)
    def _analysis_completed(
        self,
        result: dub_sync.DubSyncResult,
        plan: dub_remux.DubRemuxPlan | None,
        preview: dub_remux.DubRemuxPreview | None,
    ) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.show_result(result, plan, preview)

    def show_result(
        self,
        result: dub_sync.DubSyncResult,
        plan: dub_remux.DubRemuxPlan | None,
        preview: dub_remux.DubRemuxPreview | None = None,
    ) -> None:
        self.result = result
        self.plan = plan
        self.preview = preview
        if preview is not None and preview.output_path is not None:
            self.output_path = preview.output_path
            self.output_label.setText(f"Output: {self.output_path}")
        self.verdict.setText(f"{CONFIDENCE_TEXT.get(result.confidence, result.confidence)}\n{result.confidence_score}/100")
        self._set_verdict_style(
            {"high": "verdictHigh", "medium": "verdictMedium"}.get(result.confidence, "verdictLow")
        )
        self.offset_value.setText(describe_offset(result))
        self.speed_value.setText(describe_speed(result))
        self.agreement_value.setText(describe_agreement(result))
        self.chart.set_result(result)
        self.details.setText(self._details_html(result))
        self._append_log("")
        for line in dub_sync.summary_lines(result):
            self._append_log(line)
        if plan is not None:
            self._populate_tracks(plan, preview)
            for line in dub_remux.plan_summary_lines(plan):
                self._append_log(line)
            if preview is not None:
                for line in dub_remux.preview_lines(preview):
                    self._append_log(line)
        if result.correction is None:
            self._set_status("No reliable sync was found. Check that both files are the same film and edition.")
        elif result.usable:
            self._set_status("Sync looks good. Review the tracks and press Create MKV.")
        else:
            self._set_status("The sync is uncertain. Read the notes above before creating the MKV.")
        self._refresh_state()

    def _details_html(self, result: dub_sync.DubSyncResult) -> str:
        muted = self.chart.colors.get("muted", DEFAULT_COLORS["muted"])
        warn = self.chart.colors.get("warn", DEFAULT_COLORS["warn"])
        items: list[str] = []
        compared = (
            f"Compared {stream_caption(result.pair.reference)} from the remux with "
            f"{stream_caption(result.pair.source)} from the dubs"
        )
        if not result.pair.same_language:
            compared += ", using only music and effects because no language is shared"
        items.append(f"<span style='color:{muted}'>{_escape(compared)}.</span>")
        if result.correction is not None:
            items.append(
                "Correction applied to every dub track: "
                f"<b><code>--sync {_escape(result.correction.mkvmerge_value)}</code></b>"
            )
        for warning in result.warnings:
            items.append(f"<span style='color:{warn}'>⚠ {_escape(warning)}</span>")
        for zone in result.zones:
            items.append(f"• {_escape(zone.description)}")
        for note in result.notes:
            if note.startswith("Container start times") and max(
                abs(result.reference.start_seconds), abs(result.source.start_seconds)
            ) < 0.05:
                continue
            items.append(f"<span style='color:{muted}'>{_escape(note)}</span>")
        return "<br>".join(items)

    # -- step 3 -------------------------------------------------------------

    def _populate_tracks(
        self,
        plan: dub_remux.DubRemuxPlan,
        preview: dub_remux.DubRemuxPreview | None = None,
    ) -> None:
        self._populating_tracks = True
        rows = self._preview_rows(preview) if preview is not None else self._plan_rows(plan)
        muted = QBrush(QColor(self.chart.colors.get("muted", DEFAULT_COLORS["muted"])))
        self.tracks_table.setRowCount(len(rows))
        for row, (key, include, values, tooltips) in enumerate(rows):
            keep = QTableWidgetItem()
            keep.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            keep.setCheckState(Qt.Checked if include else Qt.Unchecked)
            keep.setData(Qt.UserRole, key)
            if key[1] == "video":
                keep.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.tracks_table.setItem(row, 0, keep)
            for column, value in enumerate(values, start=1):
                item = QTableWidgetItem(value)
                item.setToolTip(tooltips.get(column, value))
                if not include:
                    item.setForeground(muted)
                self.tracks_table.setItem(row, column, item)
        self._fit_table_height()
        self._populating_tracks = False

    @staticmethod
    def _source_label(source_index: int) -> str:
        return "Remux" if source_index == dub_remux.REFERENCE_SOURCE else "Dubs"

    @staticmethod
    def _type_label(track_type: str) -> str:
        return {"subtitles": "Subtitle"}.get(track_type, track_type.capitalize())

    @staticmethod
    def _language_label(track_type: str, language: str) -> str:
        if track_type == "video" or not language:
            return ""
        return organizer.language_display_name(language)

    def _plan_rows(self, plan: dub_remux.DubRemuxPlan) -> list[tuple]:
        type_order = {"video": 0, "audio": 1, "subtitles": 2}
        decisions = sorted(
            (decision for decision in plan.decisions if decision.track_type != "video" or decision.include),
            key=lambda item: (type_order.get(item.track_type, 9), item.source_index),
        )
        rows = []
        for decision in decisions:
            values = [
                self._source_label(decision.source_index),
                self._type_label(decision.track_type),
                self._language_label(decision.track_type, decision.language),
                decision.name,
                "",
                decision.codec,
                decision.reason,
            ]
            key = (decision.source_index, decision.track_type, decision.track_id)
            rows.append((key, decision.include, values, {}))
        return rows

    def _preview_rows(self, preview: dub_remux.DubRemuxPreview) -> list[tuple]:
        rows = []
        for track in preview.tracks:
            if track.track_type == "video" and not track.include:
                continue
            name = track.name or (track.codec if track.track_type == "video" else "")
            tooltips = {}
            if track.original_name and track.original_name != name:
                tooltips[4] = f"{name}\nName in the source file: {track.original_name}"
            values = [
                self._source_label(track.source_index),
                self._type_label(track.track_type),
                self._language_label(track.track_type, track.language),
                name if track.include else (track.original_name or name),
                ", ".join(track.flags),
                track.codec,
                track.reason,
            ]
            rows.append((track.key, track.include, values, tooltips))
        return rows

    def _fit_table_height(self) -> None:
        table = self.tracks_table
        rows_height = sum(table.rowHeight(row) for row in range(table.rowCount()))
        height = table.horizontalHeader().height() + rows_height + 2 * table.frameWidth() + 4
        table.setMinimumHeight(max(120, min(height, 900)))
        table.setMaximumHeight(max(120, min(height, 900)))

    def _track_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_tracks or item.column() != 0 or self.plan is None:
            return
        key = item.data(Qt.UserRole)
        if not key:
            return
        source_index, track_type, track_id = key
        include = item.checkState() == Qt.Checked
        self.plan.set_included(source_index, track_type, track_id, include)
        muted = QBrush(QColor(self.chart.colors.get("muted", DEFAULT_COLORS["muted"])))
        normal = self.tracks_table.palette().text()
        for column in range(1, self.tracks_table.columnCount()):
            cell = self.tracks_table.item(item.row(), column)
            if cell is not None:
                cell.setForeground(normal if include else muted)
        if self.preview is not None:
            self._set_status("Updating the final track list…")
            self._preview_timer.start()

    def _refresh_preview(self) -> None:
        if self.plan is None:
            return
        if self.busy:
            self._preview_timer.start()
            return
        args, config_path = self._organizer_args()
        if args is None:
            return
        self.progress.setRange(0, 0)
        worker = PreviewWorker(self.plan, args, config_path)
        worker.log.connect(self._append_log)
        self._start(worker, self._preview_completed, self._preview_failed)

    @Slot(object)
    def _preview_completed(self, preview: dub_remux.DubRemuxPreview) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.preview = preview
        if self.plan is not None:
            self._populate_tracks(self.plan, preview)
        self._set_status("Track list updated. Press Create MKV when ready.")

    @Slot(str)
    def _preview_failed(self, message: str) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self._set_status(message.strip().splitlines()[0] if message.strip() else "Could not update the track list.")
        self._append_log(message)

    # -- remux --------------------------------------------------------------

    def start_remux(self) -> None:
        if self.busy or self.plan is None or self.result is None:
            return
        if self.services.other_task_running():
            QMessageBox.information(self, "Another task is running", "Wait for the current task to finish first.")
            return
        if not self.result.usable:
            answer = QMessageBox.question(
                self,
                "Uncertain sync",
                "The sync check is not reliable for this pair of files. Create the MKV anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        self._preview_timer.stop()
        args, config_path = self._organizer_args(dry_run=False)
        if self.output_path is not None and self.output_path.exists():
            answer = QMessageBox.question(
                self,
                "Replace the existing MKV?",
                f"{self.output_path.name} already exists in {self.output_path.parent}.\n\nReplace it?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
            args.overwrite = True
        self.progress.setRange(0, 0)
        self._set_status("Creating the MKV…")
        worker = RemuxWorker(self.plan, args, config_path)
        worker.log.connect(self._append_log)
        worker.progress.connect(self._progress)
        self._start(worker, self._remux_completed, self._task_failed)

    @Slot(object)
    def _remux_completed(self, result: organizer.BatchRunResult) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        report = result.reports[0] if result.reports else {}
        output = report.get("output") or report.get("output_path") or ""
        if result.cancelled:
            self._set_status("Cancelled.")
        elif result.failures:
            message = report.get("message") or "see details"
            self._set_status(f"The remux failed: {message}")
            self._toggle_log(True)
            self.log_toggle.setChecked(True)
        else:
            self._set_status(f"Done: {output}" if output else "Done.")

    @Slot(str)
    def _task_failed(self, message: str) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        first_line = message.strip().splitlines()[0] if message.strip() else "unknown error"
        self._set_status(first_line)
        self._append_log(message)

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None and hasattr(worker, "cancel"):
            worker.cancel()
            self._set_status("Cancelling…")

    # -- threads --------------------------------------------------------------

    def _start(self, worker: QObject, on_completed, on_failed) -> None:
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(on_completed)
        worker.failed.connect(on_failed)
        worker.completed.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._thread_finished)
        self._thread = thread
        self._worker = worker
        thread.start()
        self._refresh_state()
        self.busy_changed.emit(True)

    @Slot()
    def _thread_finished(self) -> None:
        if self._thread is not None:
            self._thread.deleteLater()
        if self._worker is not None:
            self._worker.deleteLater()
        self._thread = None
        self._worker = None
        self._refresh_state()
        self.busy_changed.emit(False)

    def wait_until_idle(self, timeout_ms: int = 600_000) -> None:
        """Block until the running task ends (tests and screenshots)."""
        if self._thread is not None:
            self._thread.wait(timeout_ms)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
