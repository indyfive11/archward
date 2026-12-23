"""archward main window.

Layout (Phase 5):
  ┌─────────────────────────────────────────────────────┐
  │ Toolbar:  [Run Dry-Run] [Run Update]  Distro: ...   │
  ├──────────────┬──────────────────────────────────────┤
  │ Phase rail   │ QStackedWidget — active phase view   │
  │              │                                      │
  │              │                                      │
  ├──────────────┼──────────────────────────────────────┤
  │              │ Log pane (collapsible bottom dock)   │
  ├──────────────┴──────────────────────────────────────┤
  │ Status bar                                          │
  └─────────────────────────────────────────────────────┘

Pipeline runs in a QThread. PhaseEvent crosses the boundary via QtEventBridge.
HIGH-risk approval and gate-override use GuiPrompter (BlockingQueuedConnection).
"""

from __future__ import annotations

import logging
import threading
from enum import Enum
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QSettings, QThread, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from archward.app import build_config, build_sudo_strategy
from archward.config.staleness import config_stamp, is_stale
from archward.events import (
    EventBus,
    GateResultsPayload,
    HookResultsPayload,
    PacnewFilesPayload,
    PhaseEvent,
    PhaseEventKind,
    RiskPendingPayload,
    SnapshotDonePayload,
    SnapshotProgressPayload,
    TransactionPreviewPayload,
    VerifyResultPayload,
)
from archward.logging_setup import setup_logging
from archward.models.config import ConfigModel
from archward.pipeline.pipeline import Mode, PipelineResult, run_pipeline
from archward.pipeline.report import TAG_META
from archward.privilege.sudo import SudoStrategy
from archward.system import notify
from archward.system.distro import detect_distro
from archward.ui.dialogs.preferences import PreferencesDialog
from archward.ui.dialogs.snapshot_browser import SnapshotBrowser
from archward.ui.grip_splitter import GripSplitter
from archward.ui.log_pane import LogPane
from archward.ui.phase_rail import PhaseRail
from archward.ui.prompter import GuiPrompter, PkgbuildPrompter, UpdatePrompter
from archward.ui.qt_bus import QtEventBridge
from archward.ui.views.gates_view import GatesView
from archward.ui.views.pacnew_view import PacnewView
from archward.ui.views.result_banner import ResultBanner
from archward.ui.views.risk_view import RiskView
from archward.ui.views.snapshot_view import SnapshotView
from archward.ui.views.update_view import UpdateView
from archward.ui.views.verify_view import VerifyView

log = logging.getLogger(__name__)


# Phase name → view widget key used for the stacked widget.
# No mapping for "result" — the result is shown in a persistent bottom banner
# rather than swapping the central view; the user keeps their last phase
# context (risk for dry-run, verify for real updates) visible after completion.
# hooks_pre/hooks_post route to the Verify view, which has a dedicated
# "hooks" bucket for their output (v0.3.1).
_PHASE_TO_VIEW = {
    "preflight": "gates",
    "snapshot": "snapshot",
    "gates": "gates",
    "risk": "risk",
    "hooks_pre": "verify",
    "update_official": "update",
    "update_aur": "update",
    "pacnew": "pacnew",
    "verify": "verify",
    "hooks_post": "verify",
}

# v0.5: rail status comes from the emitter-declared PhaseEvent.status enum;
# the old regex classification of result-message prose is gone.


class RunState(Enum):
    """Single source of truth for the window's run lifecycle (v0.4.17).

    All entry points (Run buttons, F5/Ctrl+D shortcuts, Preferences,
    Snapshot Browser, profile switch) consult this instead of poking at
    individual worker.isRunning() flags — closing the warmup-gap race where
    a second launch slipped in between warmup_done emission and delivery.
    """

    IDLE = "idle"
    WARMUP = "warmup"
    RUNNING = "running"


class WarmupWorker(QObject):
    """Runs strategy.warmup() off the Qt main thread (v0.4.5 F4b).

    The askpass dialog (ksshaskpass) blocks until the user responds; running
    warmup on the main thread would freeze the event loop. Since v0.4.17 the
    work runs on a *daemon* threading.Thread rather than a QThread: warmup
    cannot be interrupted (it sits inside `sudo -A -v`), and closing the
    window while a QThread ran meant a destroyed-running-QThread abort. A
    daemon thread simply dies with the process; a leftover askpass dialog
    exits when dismissed.
    """

    warmup_done = Signal(bool)  # True = success, False = failure

    def __init__(self, strategy: SudoStrategy, parent=None) -> None:
        super().__init__(parent)
        self.strategy = strategy
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="archward-sudo-warmup", daemon=True
        )
        self._thread.start()

    def isRunning(self) -> bool:  # noqa: N802 — QThread-compatible interface
        return self._thread is not None and self._thread.is_alive()

    def wait(self, msecs: int | None = None) -> bool:
        if self._thread is None:
            return True
        self._thread.join(None if msecs is None else msecs / 1000.0)
        return not self._thread.is_alive()

    def _run(self) -> None:
        try:
            ok = self.strategy.warmup()
        except Exception:  # noqa: BLE001 — warmup must never crash the run
            log.exception("sudo warmup raised")
            ok = False
        try:
            self.warmup_done.emit(ok)
        except RuntimeError:
            # The window (our parent QObject) was destroyed while warmup ran.
            pass


class PipelineWorker(QThread):
    finished_with_result = Signal(object)  # PipelineResult

    def __init__(
        self,
        cfg: ConfigModel,
        strategy: SudoStrategy,
        bus: EventBus,
        mode: Mode,
        prompter,
        *,
        no_aur: bool = False,
        config_path: Path | None = None,
        prompt_provider=None,
        pkgbuild_reviewer=None,
        config_stale_note: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.strategy = strategy
        self.bus = bus
        self.mode = mode
        self.prompter = prompter
        self.no_aur = no_aur
        self.config_path = config_path
        self.prompt_provider = prompt_provider
        self.pkgbuild_reviewer = pkgbuild_reviewer
        self.config_stale_note = config_stale_note
        self.cancel_event = threading.Event()
        self.result: PipelineResult | None = None

    def run(self) -> None:
        try:
            self.result = run_pipeline(
                self.cfg,
                self.strategy,
                self.bus,
                self.mode,
                no_aur=self.no_aur,
                cancel_event=self.cancel_event,
                prompter=self.prompter,
                config_path=self.config_path,
                prompt_provider=self.prompt_provider,
                pkgbuild_reviewer=self.pkgbuild_reviewer,
                config_stale_note=self.config_stale_note,
            )
        except Exception:  # noqa: BLE001
            log.exception("pipeline raised; emitting None result")
            self.result = None
        self.finished_with_result.emit(self.result)


class MainWindow(QMainWindow):
    def __init__(self, config_path: Path | None = None) -> None:
        super().__init__()
        # Window title reflects the active profile so the user can tell at a
        # glance which config a launched window edits.
        self.config_path = config_path
        if config_path is not None:
            self.setWindowTitle(f"Archward — profile: {config_path.stem}")
        else:
            self.setWindowTitle("Archward")
        self.setMinimumSize(900, 600)
        self.resize(1200, 800)

        # Persist the active profile path so the next launch (without
        # --profile) can reopen it if the remember-last-used toggle is on.
        # No-op when the toggle is off; safe to call unconditionally.
        from archward.ui.persistent_state import set_last_used_profile_path, get_remember_last_profile
        if get_remember_last_profile():
            set_last_used_profile_path(config_path)

        # ── State ──────────────────────────────────────────────────────────
        # Stale-config detection (#6a): fingerprint the file BEFORE loading —
        # a write racing the load then reads as stale (false WARN beats a
        # silent stale run). First run: the loader writes defaults, so a
        # None stamp is re-taken after the load.
        self._cfg_stamp = config_stamp(self._effective_config_path())
        self.cfg = build_config(config_path)
        if self._cfg_stamp is None:
            self._cfg_stamp = config_stamp(self._effective_config_path())
        setup_logging(self.cfg.general.log_dir, keep_logs=self.cfg.general.keep_logs)
        self.bus: EventBus | None = None
        self.bridge: QtEventBridge | None = None
        self.strategy: SudoStrategy = build_sudo_strategy(self.cfg)
        # Prompter is built after the views — it needs a RiskView reference
        # for the v0.3.0 inline-decision flow.
        self.prompter: GuiPrompter | None = None
        # v0.4.0 update prompter: routes pacman/AUR interactive prompts to the
        # UpdateView's inline input row. Built alongside the regular prompter.
        self.update_prompter: UpdatePrompter | None = None
        # v0.4.0 PKGBUILD review prompter: surfaces the PkgbuildReviewDialog
        # per AUR package when noconfirm=False.
        self.pkgbuild_prompter: PkgbuildPrompter | None = None
        self.worker: PipelineWorker | None = None
        self._warmup_worker: WarmupWorker | None = None
        self._pending_mode: Mode | None = None
        self._run_state: RunState = RunState.IDLE
        # Set when closeEvent had to defer because the pipeline was still
        # finishing; _on_pipeline_done completes the close.
        self._close_requested = False

        # ── Phase views ────────────────────────────────────────────────────
        self._views = {
            "snapshot": SnapshotView(),
            "gates": GatesView(),
            "risk": RiskView(),
            "update": UpdateView(),
            "pacnew": PacnewView(),
            "verify": VerifyView(),
        }
        self.prompter = GuiPrompter(risk_view=self._views["risk"], parent=self)
        self.update_prompter = UpdatePrompter(
            update_view=self._views["update"], parent=self
        )
        self.pkgbuild_prompter = PkgbuildPrompter(main_window=self)
        self._stack = QStackedWidget()
        for v in self._views.values():
            self._stack.addWidget(v)
        # Idle default — snapshot page is fine; first phase event will switch.
        self._stack.setCurrentWidget(self._views["snapshot"])

        self._rail = PhaseRail()
        self._rail.setMinimumWidth(180)
        self._rail.phase_clicked.connect(self._on_rail_clicked)
        self._log = LogPane()
        self._result_banner = ResultBanner()

        # Log pane header: "Log" label + flat Clear button.
        log_header_label = QLabel("Log")
        log_header_label.setStyleSheet("font-weight: bold;")
        log_clear_btn = QPushButton("Clear")
        log_clear_btn.setFlat(True)
        log_clear_btn.setFixedHeight(20)
        log_clear_btn.clicked.connect(self._log.clear_log)
        log_header = QWidget()
        log_header_layout = QHBoxLayout(log_header)
        log_header_layout.setContentsMargins(4, 2, 4, 2)
        log_header_layout.addWidget(log_header_label)
        log_header_layout.addStretch(1)
        log_header_layout.addWidget(log_clear_btn)
        log_container = QWidget()
        log_container_layout = QVBoxLayout(log_container)
        log_container_layout.setContentsMargins(0, 0, 0, 0)
        log_container_layout.setSpacing(0)
        log_container_layout.addWidget(log_header)
        log_container_layout.addWidget(self._log)

        # Vertical splitter: stacked-view (top) + log (bottom, collapsible).
        right_split = GripSplitter(Qt.Orientation.Vertical)
        right_split.addWidget(self._stack)
        right_split.addWidget(log_container)
        right_split.setStretchFactor(0, 3)
        right_split.setStretchFactor(1, 1)
        right_split.setSizes([550, 180])

        # Horizontal splitter: rail + right-side stack.
        main_split = GripSplitter(Qt.Orientation.Horizontal)
        main_split.addWidget(self._rail)
        main_split.addWidget(right_split)
        main_split.setStretchFactor(0, 0)
        main_split.setStretchFactor(1, 1)
        main_split.setSizes([240, 960])

        # Restore persisted splitter positions (overrides defaults above).
        _s = QSettings()
        if (_rs := _s.value("ui/right_split_sizes")):
            right_split.setSizes([int(x) for x in str(_rs).split(",")])
        if (_ms := _s.value("ui/main_split_sizes")):
            main_split.setSizes([int(x) for x in str(_ms).split(",")])
        self._right_split = right_split
        self._main_split = main_split

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(main_split)
        layout.addWidget(self._result_banner)  # persistent strip at the bottom
        self.setCentralWidget(central)

        # ── Toolbar ────────────────────────────────────────────────────────
        toolbar = QToolBar()
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        # Brand cue: shield icon + "Archward <version>" — added as two
        # direct toolbar widgets, NOT wrapped in a QWidget+QHBoxLayout.
        # An earlier attempt used a custom container which collapsed to
        # zero width when the toolbar re-laid-out under heavy paint
        # pressure (visible as the brand chip vanishing during pacman
        # -Syu and never coming back). Two plain QLabels added directly
        # let the toolbar's own layout manage their geometry.
        from archward import __version__
        from archward.ui.icon import archward_icon
        from archward.ui.theme import brand_palette
        _brand_accent = brand_palette().accent_text_css
        _icon_lbl = QLabel()
        _icon_lbl.setPixmap(archward_icon().pixmap(22, 22))
        _icon_lbl.setContentsMargins(8, 0, 4, 0)
        toolbar.addWidget(_icon_lbl)
        _name_lbl = QLabel(f"<b>Archward</b> {__version__}")
        _name_lbl.setStyleSheet(f"color: {_brand_accent}; padding-right: 8px;")
        toolbar.addWidget(_name_lbl)
        toolbar.addSeparator()

        self._dry_btn = QPushButton("Run Dry-Run")
        self._dry_btn.setToolTip("Run Dry-Run (Ctrl+D)")
        self._dry_btn.clicked.connect(lambda: self._start_run(Mode.DRY_RUN))
        toolbar.addWidget(self._dry_btn)

        self._update_btn = QPushButton("Run Update")
        self._update_btn.setToolTip(
            "Run pacman -Syu and the AUR phase (F5). "
            "HIGH RISK packages will prompt for confirmation."
        )
        self._update_btn.clicked.connect(lambda: self._start_run(Mode.INTERACTIVE))
        toolbar.addWidget(self._update_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setToolTip(
            "Request cancellation. The package transaction currently running "
            "is allowed to finish (interrupting pacman mid-transaction risks "
            "database corruption); all remaining phases are skipped."
        )
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        toolbar.addWidget(self._cancel_btn)

        toolbar.addSeparator()
        self._snap_btn = QPushButton("Snapshot Browser…")
        self._snap_btn.setToolTip(
            "Browse past snapshots; restore individual configs or downgrade "
            "specific packages from /var/cache/pacman/pkg/ (Ctrl+B)."
        )
        self._snap_btn.clicked.connect(self._open_snapshot_browser)
        toolbar.addWidget(self._snap_btn)

        self._prefs_btn = QPushButton("Preferences…")
        self._prefs_btn.setToolTip("Open Preferences (Ctrl+,)")
        self._prefs_btn.clicked.connect(self._open_preferences)
        toolbar.addWidget(self._prefs_btn)

        toolbar.addSeparator()
        distro = detect_distro()
        toolbar.addWidget(QLabel(f"  Distro: {distro.pretty_name}  "))

        # Spacer — right-aligns any future toolbar widgets.
        _spacer = QWidget()
        _spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(_spacer)

        self._toolbar = toolbar

        # Wayland paint-buffer heartbeat: KWin can drop the compositor surfaces
        # of widgets that haven't been repainted recently while another widget
        # (the log pane) is generating continuous repaints. A 500 ms timer nudges
        # every "quiet" chrome widget so the compositor keeps their surfaces alive.
        # Started in _launch_pipeline(), stopped in _on_pipeline_done().
        self._paint_heartbeat = QTimer(self)
        self._paint_heartbeat.setInterval(500)
        self._paint_heartbeat.timeout.connect(self._repaint_chrome)

        # Connect orphan CTA in the result banner to the manager dialog.
        self._result_banner.orphan_manage_requested.connect(self._open_orphan_manager)
        self._result_banner.rollback_requested.connect(self._on_rollback_requested)

        # ── Tools menu ─────────────────────────────────────────────────────
        tools_menu = self.menuBar().addMenu("&Tools")
        tools_menu.addAction("Manage Orphan Packages…", lambda: self._open_orphan_manager([]))
        tools_menu.addAction("Run History…", self._open_run_history)

        # ── Help menu ──────────────────────────────────────────────────────
        help_menu = self.menuBar().addMenu("&Help")
        help_menu.addAction("Setup Wizard…", self._open_welcome_wizard)
        help_menu.addSeparator()
        help_menu.addAction("About archward", self._open_about)

        # ── Keyboard shortcuts ─────────────────────────────────────────────
        QShortcut(QKeySequence("F5"),     self).activated.connect(
            lambda: self._start_run(Mode.INTERACTIVE))
        QShortcut(QKeySequence("Ctrl+D"), self).activated.connect(
            lambda: self._start_run(Mode.DRY_RUN))
        QShortcut(QKeySequence("Ctrl+,"), self).activated.connect(self._open_preferences)
        QShortcut(QKeySequence("Ctrl+B"), self).activated.connect(self._open_snapshot_browser)

        # ── Status bar ─────────────────────────────────────────────────────
        self._status = QStatusBar()
        self.setStatusBar(self._status)
        if config_path is not None:
            self._status.showMessage(f"Ready. (profile: {config_path.stem} — {config_path})")
        else:
            self._status.showMessage("Ready.")

        # Track snapshot step progress (parsed from log lines "[N/6] ...").
        self._snapshot_step = 0

    # ── Run control ────────────────────────────────────────────────────────

    def _start_run(self, mode: Mode) -> None:
        # Run-state machine (v0.4.17): every entry point funnels through this
        # single guard. The old per-worker isRunning() checks had a gap — F5
        # pressed between warmup_done emission and queued delivery passed both
        # guards and launched a second pipeline.
        if self._run_state is not RunState.IDLE:
            return
        self._run_state = RunState.WARMUP
        self._reset_views()
        self._dry_btn.setEnabled(False)
        self._update_btn.setEnabled(False)
        self._cancel_btn.setEnabled(True)
        self._pending_mode = mode

        # v0.4.5 F4b: run warmup on a background thread so the askpass dialog
        # (ksshaskpass) doesn't freeze the event loop. The status bar stays
        # responsive and repaints correctly while waiting for the user's
        # password. _on_warmup_done starts the pipeline when warmup finishes.
        self._status.showMessage("Authenticating…")
        self._warmup_worker = WarmupWorker(self.strategy, parent=self)
        self._warmup_worker.warmup_done.connect(self._on_warmup_done)
        self._warmup_worker.start()

    def _on_warmup_done(self, ok: bool) -> None:
        if ok:
            log.info("sudo warmup succeeded — timestamp warm")
        else:
            log.warning("sudo warmup failed; the pipeline will re-prompt on first sudo call")
            self._status.showMessage(
                "sudo warmup failed — askpass may prompt again during the run."
            )
        mode = self._pending_mode
        self._pending_mode = None
        if mode is None:
            # Cancelled during warmup — nothing to launch.
            self._to_idle("Run cancelled.")
            return
        # Warmup failure is non-fatal: the pipeline re-prompts on the first
        # sudo call inside snapshot. Proceed regardless.
        self._run_state = RunState.RUNNING
        self._launch_pipeline(mode)

    def _on_cancel_clicked(self) -> None:
        self._cancel_btn.setEnabled(False)
        if self._run_state is RunState.WARMUP:
            # Not launched yet — drop the pending launch. State returns to
            # IDLE when the warmup thread reports back (it cannot be
            # interrupted while sitting inside `sudo -A -v`).
            self._pending_mode = None
            self._status.showMessage("Cancelling…")
            return
        if self._run_state is RunState.RUNNING and self.worker is not None:
            self.worker.cancel_event.set()
            self._cancel_all_prompts()
            self._status.showMessage(
                "Cancelling — pacman finishes its current transaction; "
                "remaining phases are skipped."
            )

    def _cancel_all_prompts(self) -> None:
        """Unblock every prompter a worker thread could be waiting on."""
        for p in (self.prompter, self.update_prompter, self.pkgbuild_prompter):
            if p is not None:
                p.cancel_pending()

    def _to_idle(self, status_msg: str | None = None) -> None:
        self._run_state = RunState.IDLE
        self._dry_btn.setEnabled(True)
        self._update_btn.setEnabled(True)
        self._cancel_btn.setEnabled(False)
        if status_msg:
            self._status.showMessage(status_msg)

    def _launch_pipeline(self, mode: Mode) -> None:
        label = "dry-run" if mode is Mode.DRY_RUN else "update"
        self._status.showMessage(f"Running {label}…")

        # Fresh bus per run so old subscribers don't pile up. The previous
        # run's bridge is released here (not in _on_pipeline_done) because
        # the old bus — which the Snapshot Browser may still route rollback
        # log lines through between runs — holds a subscription to it.
        if self.bridge is not None:
            self.bridge.deleteLater()
        self.bus = EventBus()
        self.bridge = QtEventBridge(self.bus, parent=self)
        self.bridge.event.connect(self._on_phase_event)

        # PacnewView's per-row actions need access to sudo + bus.
        self._views["pacnew"].set_context(self.strategy, self.bus)

        stale_note = None
        if is_stale(self._effective_config_path(), self._cfg_stamp):
            stale_note = (
                "config.toml changed on disk after it was loaded — this run "
                "uses the OLD settings; restart archward to pick up the file"
            )
        self.worker = PipelineWorker(
            self.cfg,
            self.strategy,
            self.bus,
            mode,
            self.prompter,
            config_path=self.config_path,
            config_stale_note=stale_note,
            prompt_provider=self.update_prompter.prompt if self.update_prompter else None,
            pkgbuild_reviewer=self.pkgbuild_prompter,
            parent=self,
        )
        self.worker.finished_with_result.connect(self._on_pipeline_done)
        # Per-run QThread objects used to accumulate on the window until
        # close; release each one once its thread has actually finished.
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
        self._paint_heartbeat.start()

    def _effective_config_path(self):
        """The file self.cfg was built from (None profile = default path)."""
        from archward.config.loader import default_config_path
        return self.config_path if self.config_path is not None else default_config_path()

    def _reset_views(self) -> None:
        self._rail.reset()
        self._log.clear_log()
        self._snapshot_step = 0
        self._result_banner.reset()
        for v in self._views.values():
            if hasattr(v, "reset"):
                v.reset()

    def _warmup_sudo_for_run(self) -> bool:
        """Prime the sudo timestamp via askpass before the pipeline starts.

        Runs `sudo -A -v` synchronously on the main thread. The askpass
        binary (ksshaskpass on KDE) shows its own dialog while we block;
        this is the same UX as the CLI path's setup_app warmup. Returns
        True on success, False on failure — failure is non-fatal: the
        pipeline will simply re-prompt at the first sudo call inside
        snapshot, matching pre-v0.4.2 behavior.

        Calling this here (rather than in __init__) means archward
        doesn't pop a password prompt unless the user actually clicks
        Run / Dry-Run.
        """
        self._status.showMessage("Authenticating with sudo…")
        # Give Qt a tick to repaint the status bar before the blocking call.
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.processEvents()
        try:
            ok = self.strategy.warmup()
        except Exception:  # noqa: BLE001 — warmup must never crash the run
            log.exception("sudo warmup raised")
            ok = False
        if ok:
            log.info("sudo warmup succeeded — timestamp warm")
        else:
            log.warning("sudo warmup failed; the pipeline will re-prompt on first sudo call")
            self._status.showMessage(
                "sudo warmup failed — askpass may prompt again during the run."
            )
        return ok

    # ── Event routing ──────────────────────────────────────────────────────

    def _on_rail_clicked(self, phase: str) -> None:
        """Rail-click navigation: switch the central view to the clicked phase."""
        view_key = _PHASE_TO_VIEW.get(phase)
        if view_key and view_key in self._views:
            self._stack.setCurrentWidget(self._views[view_key])

    def _on_phase_event(self, ev: PhaseEvent) -> None:
        view_key = _PHASE_TO_VIEW.get(ev.phase)
        if view_key:
            self._stack.setCurrentWidget(self._views[view_key])
            self._rail.select_phase(ev.phase)

        if ev.kind is PhaseEventKind.PHASE_START:
            self._rail.set_status(ev.phase, "running")
            self._log.append_line(f"[{ev.phase}] {ev.message or ''}")
            # Update phase-specific view header.
            if ev.phase == "update_official":
                self._views["update"].set_header("Running pacman -Syu")
            elif ev.phase == "update_aur":
                self._views["update"].set_header("Running AUR helper")

        elif ev.kind is PhaseEventKind.PHASE_LOG:
            msg = ev.message or ""
            self._log.append_line(msg)
            # Update stream view for update_*/pacnew live output.
            if ev.phase in ("update_official", "update_aur"):
                self._views["update"].append(msg)

        elif ev.kind is PhaseEventKind.PHASE_PROGRESS:
            # Typed progress (v0.5) — the human log line for the same step
            # arrives separately as PHASE_LOG; this drives widgets only.
            if isinstance(ev.payload, SnapshotProgressPayload):
                self._snapshot_step = ev.payload.step
                self._views["snapshot"].note_step(ev.payload.step)

        elif ev.kind is PhaseEventKind.PHASE_RESULT:
            if ev.status is not None:
                self._rail.set_status(ev.phase, ev.status.value)
            self._log.append_line(f"  → {ev.message or ''}")
            self._absorb_payload(ev)

    def _absorb_payload(self, ev: PhaseEvent) -> None:
        """Route a typed PHASE_RESULT payload to its view.

        Dispatch is on (payload type, phase) — hooks and gates payloads are
        shared shapes routed by which phase emitted them. A payload model
        with no branch here is simply not rendered (the models are frozen
        and carried by reference; no re-validation round trip).
        """
        p = ev.payload
        if p is None:
            return
        if isinstance(p, GateResultsPayload):
            self._views["gates"].set_results(list(p.results))
        elif isinstance(p, SnapshotDonePayload):
            # Snapshot result fires after all steps — mark all complete.
            self._views["snapshot"].mark_complete()
        elif isinstance(p, RiskPendingPayload):
            self._views["risk"].set_pending(list(p.pending))
            if p.check_error:
                # Previously silently discarded (v0.5 fix): the user saw an
                # empty risk table with no explanation when checkupdates broke.
                self._views["risk"].set_check_error(p.check_error)
        elif isinstance(p, TransactionPreviewPayload):
            self._views["risk"].set_preview_banner(
                p.replacement_count, p.conflict_count,
                probe_conflicts=p.probe_conflicts,
                probe_failed_reason=p.probe_failed_reason,
            )
        elif isinstance(p, PacnewFilesPayload):
            self._views["pacnew"].set_files(list(p.files))
        elif isinstance(p, VerifyResultPayload):
            self._views["verify"].set_result(p.result)
        elif isinstance(p, HookResultsPayload):
            if ev.phase == "hooks_pre":
                self._views["verify"].set_pre_hooks(p.results)
            else:
                self._views["verify"].set_post_hooks(p.results)

    # ── Completion ─────────────────────────────────────────────────────────

    def _on_pipeline_done(self, result: PipelineResult | None) -> None:
        # Lifecycle teardown FIRST — including on the pipeline-raised (None)
        # path, which previously returned before the heartbeat stop and left
        # a 2 Hz repaint timer running forever while idle.
        self._paint_heartbeat.stop()
        self.worker = None  # finished→deleteLater releases the QThread object
        self._to_idle()
        if self._close_requested:
            # The user already closed the window while the pipeline finished.
            self.close()
            return
        if result is None:
            self._status.showMessage("Pipeline failed unexpectedly — see log.")
            self._repaint_chrome()
            return
        if result.config_rewritten:
            # The pipeline rewrote the active config file (one-shot aur.skip
            # reset) — reload so the next run doesn't use the stale model.
            from archward.config.loader import load_config
            try:
                self.cfg = load_config(self.config_path)
                self._cfg_stamp = config_stamp(self._effective_config_path())
            except Exception:  # noqa: BLE001 — keep the in-memory cfg on parse failure
                log.exception("could not reload config after pipeline rewrite")
        if result.summary:
            tag = result.summary.tag
            meta = TAG_META.get(tag)
            self._rail.set_status("result", meta.rail_status if meta else "warn")
            self._status.showMessage(f"Done. {tag}")
            self._log.append_line("")
            self._log.append_line(f"=== {tag} ===")
            for sec in result.summary.secondary_tags:
                self._log.append_line(f"  + {sec}")
            if result.aborted_reason:
                self._log.append_line(f"  reason: {result.aborted_reason}")
        # Auto-jump to the most actionable view if one stands out: verify on
        # FAIL, pacnew on PACNEW_MERGE_NEEDED. Otherwise stay on the last phase
        # view (risk for dry-run, verify for real runs).
        if result.summary:
            tag = result.summary.tag
            if tag == "RESULT:VERIFY_FAILED":
                self._stack.setCurrentWidget(self._views["verify"])
                self._rail.select_phase("verify")
            elif tag == "RESULT:PACNEW_MERGE_NEEDED" or result.pacnew_count > 0:
                self._stack.setCurrentWidget(self._views["pacnew"])
                self._rail.select_phase("pacnew")
        self._result_banner.show_result(result)
        self._rail.mark_unstarted_skipped()
        self._repaint_chrome()
        # Desktop notification on completion.
        notify.notify_completion(result, self.cfg)

    def _repaint_chrome(self) -> None:
        """Nudge every 'quiet' window widget to repaint.

        Under Wayland (KWin), a widget whose paint buffer hasn't been committed
        recently can be dropped from the compositor's surface tree while another
        widget in the same window is generating continuous repaints (e.g. the log
        pane during a pacman update). Calling update() marks each widget dirty so
        Qt re-commits their surfaces on the next frame.
        """
        self.menuBar().update()
        self._toolbar.update()
        self._rail.update()
        self._stack.currentWidget().update()
        self._status.update()

    # ── Preferences ────────────────────────────────────────────────────────

    def _open_snapshot_browser(self) -> None:
        if self._run_state is not RunState.IDLE:
            self._status.showMessage("Pipeline running — close it before browsing snapshots.")
            return
        # Reuse the active bus if a run produced one (so rollback log lines route
        # through the same log pane); otherwise the browser falls back to the
        # logging module.
        dlg = SnapshotBrowser(self.cfg, self.strategy, self.bus, parent=self)
        dlg.exec()
        dlg.deleteLater()

    def _on_rollback_requested(self, snapshot_id: str) -> None:
        if self._run_state is not RunState.IDLE:
            self._status.showMessage("Pipeline running — close it before browsing snapshots.")
            return
        dlg = SnapshotBrowser(
            self.cfg, self.strategy, self.bus, select_id=snapshot_id, parent=self
        )
        dlg.exec()
        dlg.deleteLater()

    def _open_run_history(self) -> None:
        if self._run_state is not RunState.IDLE:
            self._status.showMessage("Pipeline running — the current run appears here when it ends.")
            return
        from archward.ui.dialogs.run_history import RunHistoryDialog
        dlg = RunHistoryDialog(parent=self)
        dlg.exec()
        dlg.deleteLater()

    def _open_orphan_manager(self, orphans: list[str]) -> None:
        from archward.ui.dialogs.orphan_manager import OrphanManagerDialog
        dlg = OrphanManagerDialog(self.cfg, self.strategy, orphans=orphans, parent=self)
        dlg.exec()
        dlg.deleteLater()

    def _open_welcome_wizard(self) -> None:
        from archward.ui.dialogs.welcome_wizard import WelcomeWizard
        from PySide6.QtWidgets import QDialog
        wiz = WelcomeWizard(parent=self)
        if wiz.exec() == QDialog.DialogCode.Accepted and wiz.result_path:
            self._on_profile_switch_requested(wiz.result_path, dialog=None)

    def _open_about(self) -> None:
        from archward.ui.dialogs.about import AboutDialog
        AboutDialog(parent=self).exec()

    def _open_preferences(self) -> None:
        if self._run_state is not RunState.IDLE:
            self._status.showMessage("Pipeline running — close it before editing preferences.")
            return
        if is_stale(self._effective_config_path(), self._cfg_stamp):
            from PySide6.QtWidgets import QMessageBox
            ans = QMessageBox.warning(
                self,
                "Config changed on disk",
                "The config file changed on disk after archward loaded it.\n"
                "Preferences shows the OLD in-memory settings — saving would "
                "overwrite the newer file.\n\nOpen anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        dlg = PreferencesDialog(self.cfg, config_path=self.config_path, parent=self)
        dlg.config_saved.connect(self._on_config_saved)
        # Profile-switch handler needs the dialog reference so it can call
        # apply_profile_switch() back after rebuilding cfg.
        dlg.profile_switch_requested.connect(
            lambda new_path: self._on_profile_switch_requested(new_path, dialog=dlg)
        )
        dlg.exec()
        dlg.deleteLater()

    def _on_config_saved(self, new_cfg: ConfigModel) -> None:
        """Reload state from the freshly-saved config."""
        self.cfg = new_cfg
        self._cfg_stamp = config_stamp(self._effective_config_path())
        # Privilege/askpass may have changed → rebuild the sudo strategy.
        self.strategy = build_sudo_strategy(self.cfg)
        # Ensure new snapshot/log dirs exist before re-routing logs to them.
        self.cfg.general.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.general.log_dir.mkdir(parents=True, exist_ok=True)
        # Re-route logging if log_dir changed (otherwise the old
        # RotatingFileHandler would keep writing to the previous path).
        # setup_logging() is idempotent — it clears handlers before installing.
        setup_logging(self.cfg.general.log_dir, keep_logs=self.cfg.general.keep_logs)
        self._status.showMessage("Preferences saved.")

    def _on_profile_switch_requested(self, new_path, *, dialog) -> None:
        """Switch the running window to a different profile (or default).

        new_path: Path | None. None == default ~/.config/archward/config.toml.
        Refused while a pipeline is running (Profile tab disables the button
        in that case too; this is defense in depth).
        """
        if self._run_state is not RunState.IDLE:
            self._status.showMessage("Pipeline running — cannot switch profile.")
            return
        self.config_path = new_path
        self._cfg_stamp = config_stamp(self._effective_config_path())
        self.cfg = build_config(new_path)
        if self._cfg_stamp is None:
            self._cfg_stamp = config_stamp(self._effective_config_path())
        self.strategy = build_sudo_strategy(self.cfg)
        setup_logging(self.cfg.general.log_dir, keep_logs=self.cfg.general.keep_logs)
        if new_path is not None:
            self.setWindowTitle(f"Archward — profile: {new_path.stem}")
            self._status.showMessage(
                f"Switched to profile: {new_path.stem} — {new_path}"
            )
        else:
            self.setWindowTitle("Archward")
            self._status.showMessage("Switched to default config.")
        log.info("profile switched to %s", new_path if new_path else "(default)")
        # Persist as last-used if the QSettings toggle is on.
        from archward.ui.persistent_state import set_last_used_profile_path, get_remember_last_profile
        if get_remember_last_profile():
            set_last_used_profile_path(new_path)
        # Refresh the still-open Preferences dialog so its widgets reflect
        # the newly-active profile without the user having to close + reopen.
        if dialog is not None:
            dialog.apply_profile_switch(self.cfg, new_path)

    # ── Window lifecycle ───────────────────────────────────────────────────

    def closeEvent(self, event) -> None:  # noqa: N802
        _s = QSettings()
        _s.setValue("ui/right_split_sizes", ",".join(str(x) for x in self._right_split.sizes()))
        _s.setValue("ui/main_split_sizes", ",".join(str(x) for x in self._main_split.sizes()))
        if self._run_state is RunState.WARMUP:
            # Drop the pending launch; the daemon warmup thread dies with the
            # process (it cannot be interrupted inside `sudo -A -v`).
            self._pending_mode = None
        if self.worker is not None and self.worker.isRunning():
            self.worker.cancel_event.set()
            # If the worker is blocked waiting on any main-thread interaction
            # (HIGH-risk decision, gate override, pacman/AUR prompt, PKGBUILD
            # review modal) the user can no longer answer, force-cancel every
            # wait so the thread can exit cleanly instead of deadlocking.
            self._cancel_all_prompts()
            self.worker.wait(3000)
            if self.worker.isRunning():
                # pacman is mid-transaction and must be allowed to finish;
                # destroying a running QThread aborts the whole process.
                # Keep the window alive and close automatically once the
                # pipeline returns.
                log.warning("closeEvent: pipeline still finishing; deferring close")
                self._close_requested = True
                self._status.showMessage(
                    "Finishing the current transaction — the window closes "
                    "when it completes."
                )
                event.ignore()
                return
        super().closeEvent(event)
