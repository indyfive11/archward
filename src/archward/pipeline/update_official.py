"""Official-repo update phase — wraps `sudo pacman -Syu`."""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass

from archward.events import EventBus, PhaseStatus
from archward.models.config import ConfigModel
from archward.pacman.runner import PromptProvider, pacman_argv, run_streaming
from archward.privilege.sudo import SudoStrategy

log = logging.getLogger(__name__)

PHASE = "update_official"

# Lines worth keeping in the failure record beyond pacman's "error:"-prefixed
# ones. In the merged stream the conflict detail rides on ":: " lines, and the
# interactive prompt gets glued onto the same line as the first error ("… are
# in conflict. Remove X? [y/N] error: unresolvable package conflicts
# detected"), which a startswith("error") filter drops — exactly the line that
# says WHY (EM incident 2026-10-30). "exists in filesystem" is deliberately
# NOT matched: file-conflict failures print one such line per file (hundreds).
_DETAIL_RE = re.compile(
    r"error:|are in conflict|unresolvable package conflicts"
    r"|breaks dependency|unable to satisfy dependency",
    re.IGNORECASE,
)

# The one conflict class pacman can resolve by asking: an INSTALLED package
# must be removed to let the upgrade in. Under --noconfirm the prompt takes
# its default (No) and the transaction dies at prepare. Other failures that
# merely contain the word "conflict" (file conflicts at commit, two targets
# conflicting with each other, dep breakage) do NOT go away by answering
# prompts and must not trigger an interactive retry.
_PREPARE_CONFLICT = "failed to prepare transaction (conflicting dependencies)"
_REMOVE_PROMPT_RE = re.compile(
    r"are in conflict(?: \([^)]*\))?\. Remove (\S+)\? \[y/N\]"
)


@dataclass(frozen=True)
class OfficialUpdateOutcome:
    """Exit code plus, on failure, pacman's most relevant lines (C locale) so
    the result surfaces can say WHY instead of pointing at the raw log."""

    exit_code: int
    error_lines: tuple[str, ...] = ()


def extract_error_lines(captured: list[str], limit: int = 8) -> tuple[str, ...]:
    """Pull the most relevant failure lines from captured pacman output.

    Keeps the first "error"-prefixed header line plus the tail of detail
    lines (":: … are in conflict", dependency breakage, further errors) —
    header-first so a long detail list can't push the summary out. Falls
    back to the last non-empty lines when pacman died without any marker
    (e.g. killed, OOM).
    """
    keep: list[str] = []
    for ln in captured:
        s = ln.strip()
        if not s:
            continue
        if s.lower().startswith("error") or _DETAIL_RE.search(s):
            keep.append(s)
    # Dedupe preserving first appearance (the same conflict text shows up in
    # both the glued prompt line and pacman's final summary line — those two
    # spellings differ and both survive; true repeats collapse).
    keep = list(dict.fromkeys(keep))
    if keep:
        headers = [k for k in keep if k.lower().startswith("error")][:1]
        tail = [k for k in keep if k not in headers]
        room = max(limit - len(headers), 0)
        return tuple(headers + (tail[-room:] if room else []))
    tail_lines = [ln.strip() for ln in captured if ln.strip()]
    return tuple(tail_lines[-3:])


def conflict_removals(captured: list[str]) -> tuple[str, ...]:
    """Package names pacman asked to Remove to resolve prepare-time conflicts.

    Non-empty only for the retryable class: the prepare failure is
    "(conflicting dependencies)" AND at least one "Remove <pkg>? [y/N]"
    prompt appeared (the conflicting package is installed locally, so an
    interactive run can resolve it by answering).
    """
    if not any(_PREPARE_CONFLICT in ln for ln in captured):
        return ()
    names: list[str] = []
    for ln in captured:
        for m in _REMOVE_PROMPT_RE.finditer(ln):
            if m.group(1) not in names:
                names.append(m.group(1))
    return tuple(names)


def run_official_update(
    cfg: ConfigModel,
    strategy: SudoStrategy,
    bus: EventBus,
    ignore: list[str] | None = None,
    cancel_event: threading.Event | None = None,
    *,
    prompt_provider: PromptProvider | None = None,
    allow_conflict_retry: bool = False,
) -> OfficialUpdateOutcome:
    """Stream `pacman -Syu`. Returns the exit code + error excerpt on failure.

    When `cfg.pacman.noconfirm=False`, the caller must supply a
    `prompt_provider` so interactive prompts reach the user — the GUI wires
    its inline input row, the CLI (v0.4.18) wires a TTY provider. Without a
    provider the pipe path runs with stdin closed and pacman's prompts get
    their default answers.

    `allow_conflict_retry` (v0.5.2): when the noconfirm run dies at prepare
    on the one conflict class pacman resolves by asking ("X and Y are in
    conflict. Remove Y?"), re-run interactively (`-Su`, no second sync)
    through `prompt_provider` so the user decides instead of inheriting the
    silent No. The pipeline enables it only for interactive runs with a
    provider — never --auto, never headless.
    """
    bus.emit_start(PHASE, "Running pacman -Syu")
    argv = pacman_argv(
        list(cfg.pacman.extra_args),
        noconfirm=cfg.pacman.noconfirm,
        ignore=ignore or [],
    )
    code, captured = run_streaming(
        argv,
        strategy=strategy,
        bus=bus,
        phase=PHASE,
        cancel_event=cancel_event,
        prompt_provider=prompt_provider if not cfg.pacman.noconfirm else None,
    )

    removals = conflict_removals(captured) if code != 0 else ()
    retry_ok = (
        allow_conflict_retry
        and removals
        and cfg.pacman.noconfirm
        and prompt_provider is not None
        and not (cancel_event is not None and cancel_event.is_set())
    )
    if retry_ok:
        first_errors = extract_error_lines(captured)
        bus.emit_log(
            PHASE,
            "conflict needs a decision — pacman asks to remove: "
            + ", ".join(removals),
        )
        bus.emit_log(
            PHASE,
            "re-running interactively so you can answer (databases are "
            "already synced; -Su reproduces the same transaction)",
        )
        retry_argv = pacman_argv(
            list(cfg.pacman.extra_args),
            noconfirm=False,
            ignore=ignore or [],
            refresh=False,
        )
        code, retry_captured = run_streaming(
            retry_argv,
            strategy=strategy,
            bus=bus,
            phase=PHASE,
            cancel_event=cancel_event,
            prompt_provider=prompt_provider,
        )
        if code == 0:
            log.info(
                "conflict retry succeeded; user resolved removal of: %s",
                ", ".join(removals),
            )
            bus.emit_result(PHASE, "pacman -Syu completed (conflict resolved interactively)", PhaseStatus.PASS)
            return OfficialUpdateOutcome(exit_code=0)
        # Keep the FIRST run's diagnosis (the conflict), and append the
        # retry's own errors when it failed for a NEW reason (download, file
        # conflict after the user answered y) — blaming "declined" there
        # buried the real cause (v0.5.2 bug hunt). The decline/cancel marker
        # is used only when the retry produced no error marker of its own.
        retry_errors = tuple(
            ln for ln in extract_error_lines(retry_captured)
            if "error" in ln.lower()
        )
        if retry_errors:
            lines = first_errors + retry_errors
        else:
            lines = first_errors + (
                f"(interactive retry declined or cancelled, exit {code})",
            )
        bus.emit_result(PHASE, f"pacman -Syu FAILED (exit {code})", PhaseStatus.FAIL)
        return OfficialUpdateOutcome(exit_code=code, error_lines=lines)

    if code == 0:
        bus.emit_result(PHASE, "pacman -Syu completed", PhaseStatus.PASS)
        return OfficialUpdateOutcome(exit_code=0)
    bus.emit_result(PHASE, f"pacman -Syu FAILED (exit {code})", PhaseStatus.FAIL)
    return OfficialUpdateOutcome(exit_code=code, error_lines=extract_error_lines(captured))
