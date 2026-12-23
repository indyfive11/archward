"""GUI prompter — blocks the pipeline (worker) thread on main-thread interaction.

Two decision points:

1. **HIGH-risk approval (v0.3.0)** — uses inline interaction with the
   RiskView's checkboxes + Proceed/Cancel buttons instead of a separate
   modal. The worker thread calls `decide_high_risk(high)`; we activate
   the view's buttons via a queued signal, wait on a `threading.Event`,
   then return `(proceed, deselected_pkg_names)`. The user sees the same
   risk table they were already looking at, can uncheck specific packages,
   and clicks Proceed/Cancel inline.

2. **Gate override** — still a QMessageBox modal (it's a binary recoverable
   decision, no per-row state involved).

Implementation note: the inline approach lets the user interact with the
table (checkboxes) while the worker thread waits. The `threading.Event` is
set by Qt signal handlers running on the main thread, which unblocks the
worker.
"""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QMessageBox

from archward.aur.metadata import AurPackageInfo, fetch_aur_info
from archward.aur.pkgbuild_cache import PkgbuildCache
from archward.aur.prefetch import fetch_pkgbuild
from archward.models.gate import GateResult
from archward.models.update import PendingUpdate
from archward.pacman.prompts import PromptKind, default_response
from archward.ui.dialogs.pkgbuild_review import (
    PkgbuildReviewDialog,
    PkgbuildReviewResult,
)
from archward.ui.views.risk_view import RiskView
from archward.ui.views.update_view import UpdateView

log = logging.getLogger(__name__)


class GuiPrompter(QObject):
    """Lives on the main thread; routes prompts through inline view interactions
    or QMessageBox modals as appropriate.

    Cancellation contract (v0.4.17): every worker-thread blocking call waits
    on a threading.Event that `cancel_pending()` can set with a safe "No"
    answer — never a BlockingQueuedConnection, whose delivery a closing main
    thread cannot guarantee (destroyed-running-QThread abort)."""

    # Signal emitted from worker thread → cross-thread auto-becomes
    # QueuedConnection delivery to enable_decision on the main thread.
    _enable_risk_decision = Signal(str)

    # Gate override modal request; queued delivery, answered via _gate_event.
    _gate_override_requested = Signal(object)  # (gate,)

    def __init__(self, risk_view: RiskView, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._risk_view = risk_view
        # decide_high_risk synchronization: worker thread blocks on this event;
        # the RiskView's `decision_made` signal handler sets the answer + event.
        self._decision_event = threading.Event()
        self._decision_answer: tuple[bool, list[str]] = (False, [])
        # confirm_gate_override synchronization — same Event pattern.
        self._gate_event = threading.Event()
        self._gate_answer: bool = False

        # Cross-thread activation of the Risk view buttons. Worker emits;
        # Qt's auto-connection rules deliver via QueuedConnection because
        # the receiver lives on the main thread.
        self._enable_risk_decision.connect(self._risk_view.enable_decision)

        # RiskView's decision_made fires on the main thread when the user
        # clicks Proceed/Cancel. Auto-connection → DirectConnection since
        # GuiPrompter also lives on the main thread.
        self._risk_view.decision_made.connect(self._on_decision)

        # Gate override modal — queued (never blocking-queued) delivery.
        self._gate_override_requested.connect(self._on_gate_override_main_thread)

    # ── Pipeline-facing API (called on worker thread) ──────────────────────

    def decide_high_risk(
        self, high: list[PendingUpdate]
    ) -> tuple[bool, list[str]]:
        """Activate the RiskView's decision controls; block until user clicks.

        Returns (proceed, ignored_pkg_names). When called from the main thread
        (e.g. CLI smoke), falls back to a QMessageBox without deselect support.
        """
        if threading.current_thread() is threading.main_thread():
            proceed = self._show_high_risk_dialog_fallback(high)
            return proceed, []

        # Activate the RiskView's buttons via the queued signal. emit() on
        # the worker thread schedules enable_decision() to run on main.
        self._decision_event.clear()
        self._decision_answer = (False, [])
        prompt = (
            f"{len(high)} HIGH RISK package(s) require approval. "
            "Uncheck any you want to skip, then choose:"
        )
        self._enable_risk_decision.emit(prompt)

        # Block worker thread until the user clicks Proceed/Cancel.
        self._decision_event.wait()
        return self._decision_answer

    def confirm_gate_override(self, gate: GateResult) -> bool:
        if threading.current_thread() is threading.main_thread():
            return self._show_gate_dialog(gate)
        self._gate_event.clear()
        self._gate_answer = False
        self._gate_override_requested.emit(gate)
        self._gate_event.wait()
        return self._gate_answer

    def cancel_pending(self) -> None:
        """Unblock any in-flight worker-thread wait with a safe 'No' answer.

        Called from MainWindow (closeEvent / Cancel button) so the worker
        doesn't hang waiting on user input the user can no longer give.
        """
        self._decision_answer = (False, [])
        self._decision_event.set()
        self._gate_answer = False
        self._gate_event.set()

    # Backwards-compatible alias (pre-v0.4.17 name).
    cancel_pending_decision = cancel_pending

    # ── Main-thread slots ──────────────────────────────────────────────────

    @Slot(bool, list)
    def _on_decision(self, proceed: bool, ignored: list) -> None:
        """RiskView.decision_made handler. Runs on main thread."""
        self._decision_answer = (proceed, list(ignored))
        self._decision_event.set()

    @Slot(object)
    def _on_gate_override_main_thread(self, gate: GateResult) -> None:
        answer = self._show_gate_dialog(gate)
        self._gate_answer = answer
        self._gate_event.set()

    # ── Fallback dialog (main-thread caller) ───────────────────────────────

    def _show_high_risk_dialog_fallback(self, high: list[PendingUpdate]) -> bool:
        lines = [f"  {p.name}  {p.old_version} → {p.new_version}" for p in high]
        body = (
            f"{len(high)} HIGH RISK package(s) would be updated.\n\n"
            + "\n".join(lines)
            + "\n\nProceed?"
        )
        box = QMessageBox()
        box.setWindowTitle("archward — HIGH RISK update")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText("Proceed with HIGH RISK update?")
        box.setInformativeText(body)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _show_gate_dialog(self, gate: GateResult) -> bool:
        # v0.4.18: WARNs are worded as warnings (they didn't "fail"), and
        # gate.detail — the actual content being overridden, e.g. the unread
        # Arch News items — is shown via the expandable Details section.
        from archward.models.gate import GateStatus

        is_warn = gate.status is GateStatus.WARN
        box = QMessageBox()
        if is_warn:
            box.setWindowTitle(f"archward — warning: {gate.name}")
            box.setText(f"Pre-update warning from '{gate.name}'.")
            box.setInformativeText(f"{gate.message}\n\nProceed anyway?")
        else:
            box.setWindowTitle(f"archward — gate {gate.name}")
            box.setText(f"Gate '{gate.name}' failed.")
            box.setInformativeText(f"{gate.message}\n\nOverride and proceed?")
        box.setIcon(QMessageBox.Icon.Warning)
        if gate.detail:
            box.setDetailedText(gate.detail)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes


class UpdatePrompter(QObject):
    """Bridges pacman.runner's prompt_provider contract to the inline input
    row in UpdateView.

    Mirrors GuiPrompter's pattern: worker thread calls prompt(); we emit a
    queued signal to the main thread to surface the input row; user clicks
    Send; UpdateView fires response_ready(str); we set the answer + event;
    prompt() returns.

    Cancellation: cancel_pending() forces an empty response which the
    runner interprets as a SIGINT signal to the subprocess.
    """

    _show_prompt = Signal(str, str)  # (label, default) → UpdateView.show_prompt
    _hide_prompt = Signal()           # → UpdateView.hide_prompt

    def __init__(self, update_view: UpdateView, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._update_view = update_view
        self._event = threading.Event()
        self._answer: str = ""

        # Cross-thread show/hide of the prompt row.
        self._show_prompt.connect(self._update_view.show_prompt)
        self._hide_prompt.connect(self._update_view.hide_prompt)
        # User clicked Send → response_ready fires on main thread.
        self._update_view.response_ready.connect(self._on_response)

    def prompt(self, line: str, kind: PromptKind) -> str:
        """Worker-thread blocking call. Returns the response string ('' = cancel)."""
        if threading.current_thread() is threading.main_thread():
            # Defensive — should never happen in production, but a CLI smoke
            # run on the GUI prompter would deadlock here.
            log.warning("UpdatePrompter.prompt called on main thread; auto-cancelling")
            return ""
        # Surface a concise label — the line itself is already in the log
        # stream just above. KISS: show the last segment after "::" or the
        # whole line if no marker.
        label = line.strip()
        if "::" in label:
            label = label.split("::", 1)[1].strip()
        self._event.clear()
        self._answer = ""
        self._show_prompt.emit(label, default_response(kind, line))
        self._event.wait()
        return self._answer

    def cancel_pending(self) -> None:
        """Force an in-flight prompt() to return '' (cancel). Called from
        MainWindow.closeEvent so the worker can exit cleanly."""
        self._answer = ""
        self._hide_prompt.emit()
        self._event.set()

    @Slot(str)
    def _on_response(self, text: str) -> None:
        """Main-thread slot: UpdateView fired response_ready."""
        self._answer = text
        self._event.set()


class PkgbuildPrompter(QObject):
    """Bridges the worker-thread AUR phase to the main-thread PKGBUILD review modal.

    For each AUR-pending package, the worker calls `review(pkg)`. We fetch the
    PKGBUILD content on the worker thread (network call, keeps the GUI
    responsive), request the modal via a queued signal, and block on a
    threading.Event until the modal's verdict arrives — the same cancellable
    pattern as GuiPrompter/UpdatePrompter. `cancel_pending()` (window close /
    Cancel button) unblocks an in-flight review with CANCEL_ALL so the worker
    thread can exit instead of deadlocking on a modal that will never run.
    CANCEL_ALL short-circuits the rest of the loop in the caller.
    """

    _show_modal_requested = Signal(object, object)  # (pkg, content)

    def __init__(self, main_window: QObject) -> None:
        super().__init__(main_window)
        self._main_window = main_window
        self._cancel_all = False
        self._pkgbuild_cache = PkgbuildCache()
        self._pending_previous: str | None = None
        self._pending_previous_at: float | None = None
        self._pending_aur_info: AurPackageInfo | None = None
        self._modal_event = threading.Event()
        self._modal_result: PkgbuildReviewResult = PkgbuildReviewResult.CANCEL_ALL
        self._show_modal_requested.connect(self._on_show_modal)

    def reset(self) -> None:
        """Call before each AUR phase so a prior CANCEL_ALL doesn't leak."""
        self._cancel_all = False
        self._pkgbuild_cache.load()

    def review(self, pkg: str) -> bool:
        """Worker-thread: fetch + review one PKGBUILD. Returns True on approve.

        A CANCEL_ALL from the modal sets the prompter's internal flag;
        callers must check `cancel_all_requested()` after each review() to
        decide whether to stop iterating.
        """
        if self._cancel_all:
            return False
        if threading.current_thread() is threading.main_thread():
            log.warning("PkgbuildPrompter.review called on main thread; auto-rejecting")
            return False

        entry = self._pkgbuild_cache.get(pkg)
        self._pending_previous = entry.content if entry else None
        self._pending_previous_at = entry.approved_at if entry else None
        self._pending_aur_info = fetch_aur_info(pkg)

        # Loop on RETRY (re-fetch the PKGBUILD) until the modal returns a
        # terminal verdict.
        while True:
            if self._cancel_all:
                return False
            content = fetch_pkgbuild(pkg)
            self._modal_event.clear()
            self._modal_result = PkgbuildReviewResult.CANCEL_ALL
            self._show_modal_requested.emit(pkg, content)
            self._modal_event.wait()
            verdict = self._modal_result
            if verdict is PkgbuildReviewResult.APPROVE:
                if content is not None:
                    self._pkgbuild_cache.store(pkg, content)
                    self._pkgbuild_cache.save()
                return True
            if verdict is PkgbuildReviewResult.REJECT:
                return False
            if verdict is PkgbuildReviewResult.CANCEL_ALL:
                self._cancel_all = True
                return False
            # RETRY → re-enter the loop, fetch again.

    def cancel_all_requested(self) -> bool:
        return self._cancel_all

    def cancel_pending(self) -> None:
        """Unblock an in-flight review() with CANCEL_ALL. Called from
        MainWindow (closeEvent / Cancel button) on the main thread."""
        self._cancel_all = True
        self._modal_result = PkgbuildReviewResult.CANCEL_ALL
        self._modal_event.set()

    @Slot(object, object)
    def _on_show_modal(self, pkg: str, content: str | None) -> None:
        """Main-thread slot. Show modal, publish the verdict to the worker."""
        if self._cancel_all:
            # Cancelled while this request sat in the queue — don't show a
            # modal the user no longer wants; the worker is already unblocked.
            return
        dlg = PkgbuildReviewDialog(
            pkg, content,
            previous_content=self._pending_previous,
            previous_approved_at=self._pending_previous_at,
            aur_info=self._pending_aur_info,
            parent=self._main_window,
        )
        self._modal_result = dlg.review()
        self._modal_event.set()
