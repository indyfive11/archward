"""v0.5.2 F2 — the interactive conflict retry in run_official_update, the
default-N prompt fix, the provider-prompt patterns, and the #6a staleness
helper."""

from __future__ import annotations

import threading
from pathlib import Path

from archward.config.defaults import default_config
from archward.config.staleness import config_stamp, is_stale
from archward.events import EventBus
from archward.pacman.prompts import PromptKind, default_response, detect_prompt
from archward.pipeline import update_official

from tests.unit.test_conflict_probe import RED_ERR, RED_OUT

RED_CAPTURED = (RED_OUT + RED_ERR).splitlines()


class _SeqRunner:
    """Stub for update_official.run_streaming returning scripted outcomes."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, argv, *, strategy, bus, phase, cancel_event=None, prompt_provider=None):
        self.calls.append({"argv": list(argv), "prompt_provider": prompt_provider})
        return self.outcomes.pop(0)


def _cfg():
    cfg = default_config()
    assert cfg.pacman.noconfirm, "test premise: default config is noconfirm"
    return cfg


def _provider(line, kind):  # pragma: no cover — never actually invoked by stubs
    return "y"


def test_retry_runs_su_without_noconfirm(monkeypatch) -> None:
    runner = _SeqRunner([(1, RED_CAPTURED), (0, [])])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=_provider, allow_conflict_retry=True
    )
    assert out.exit_code == 0
    assert len(runner.calls) == 2
    first, second = runner.calls
    assert "-Syu" in first["argv"] and "--noconfirm" in first["argv"]
    # Retry: no second sync, interactive, provider wired.
    assert "-Su" in second["argv"]
    assert "-Syu" not in second["argv"]
    assert "--noconfirm" not in second["argv"]
    assert second["prompt_provider"] is _provider
    # First run keeps the pipe path (provider nulled under noconfirm).
    assert first["prompt_provider"] is None


def test_no_retry_without_allow_flag(monkeypatch) -> None:
    """--auto / headless runs (pipeline passes allow=False) fail fast."""
    runner = _SeqRunner([(1, RED_CAPTURED)])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=_provider, allow_conflict_retry=False
    )
    assert out.exit_code == 1
    assert len(runner.calls) == 1
    assert any("are in conflict" in ln for ln in out.error_lines)


def test_no_retry_without_provider(monkeypatch) -> None:
    runner = _SeqRunner([(1, RED_CAPTURED)])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=None, allow_conflict_retry=True
    )
    assert out.exit_code == 1
    assert len(runner.calls) == 1


def test_no_retry_after_cancel(monkeypatch) -> None:
    """A cancel during the first run must not launch a second privileged
    pacman (reviewer B finding 3)."""
    runner = _SeqRunner([(1, RED_CAPTURED)])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    ev = threading.Event()
    ev.set()
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(),
        cancel_event=ev, prompt_provider=_provider, allow_conflict_retry=True,
    )
    assert out.exit_code == 1
    assert len(runner.calls) == 1


def test_no_retry_on_non_conflict_failure(monkeypatch) -> None:
    """404s/signature failures contain 'error:' but are not the retryable
    class — re-prompting a doomed transaction is reviewer B finding 5."""
    captured = [
        "error: failed retrieving file 'x.pkg' from mirror : returned error: 404",
        "error: failed to commit transaction (download library error)",
    ]
    runner = _SeqRunner([(1, captured)])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=_provider, allow_conflict_retry=True
    )
    assert out.exit_code == 1
    assert len(runner.calls) == 1


def test_failed_retry_keeps_first_diagnosis(monkeypatch) -> None:
    """When the user declines/cancels the retry, the record carries the FIRST
    run's conflict lines plus a synthetic marker — not the retry's interrupt
    noise (reviewer B finding 4)."""
    runner = _SeqRunner([(1, RED_CAPTURED), (130, ["Interrupt signal received"])])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=_provider, allow_conflict_retry=True
    )
    assert out.exit_code == 130
    assert any("are in conflict" in ln for ln in out.error_lines)
    assert any("interactive retry" in ln for ln in out.error_lines)
    assert all("Interrupt signal received" != ln for ln in out.error_lines)


# ── default-N prompt fix (reviewer B finding 1) ─────────────────────────────

def test_default_response_yN_prompt_is_no() -> None:
    line = ":: a and b are in conflict. Remove b? [y/N]"
    assert detect_prompt(line) is PromptKind.YES_NO
    assert default_response(PromptKind.YES_NO, line) == "N"


def test_default_response_Yn_prompt_stays_yes() -> None:
    line = ":: Proceed with installation? [Y/n]"
    assert default_response(PromptKind.YES_NO, line) == "Y"


def test_default_response_without_line_stays_yes() -> None:
    assert default_response(PromptKind.YES_NO) == "Y"


# ── provider prompt patterns (reviewer A finding 12) ────────────────────────

def test_provider_prompt_patterns_match_real_pacman_strings() -> None:
    """pacman 7.1 prints these without a '::' prefix (verified against the
    binary's format strings); the old ':: Enter a selection (default=N)'
    spelling never matched and stalled the PTY path."""
    assert detect_prompt("Enter a number (default=1):") is PromptKind.NUMERIC
    assert detect_prompt("Enter a selection (default=all):") is PromptKind.FREE


# ── #6a staleness helper ────────────────────────────────────────────────────

def test_staleness_roundtrip(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    f.write_text("[general]\n")
    stamp = config_stamp(f)
    assert not is_stale(f, stamp)
    # In-place edit (mtime/size change).
    f.write_text("[general]\nkeep = 1\n")
    assert is_stale(f, stamp)


def test_staleness_catches_restore_from_backup(tmp_path: Path) -> None:
    """A restored backup can carry an OLDER mtime — `!=`, not `>` (reviewer C
    finding 7). os.replace also changes the inode, which the stamp sees."""
    import os

    f = tmp_path / "config.toml"
    f.write_text("new")
    bak = tmp_path / "config.bak"
    bak.write_text("old")
    os.utime(bak, (1, 1))  # ancient mtime
    stamp = config_stamp(f)
    os.replace(bak, f)
    assert is_stale(f, stamp)


def test_staleness_missing_file_and_none_path(tmp_path: Path) -> None:
    missing = tmp_path / "nope.toml"
    assert config_stamp(missing) is None
    assert not is_stale(None, None)
    # Stamped-present file deleted afterwards = stale.
    f = tmp_path / "c.toml"
    f.write_text("x")
    stamp = config_stamp(f)
    f.unlink()
    assert is_stale(f, stamp)


def test_failed_retry_keeps_real_new_error(monkeypatch) -> None:
    """The user answered y but the retry died for a NEW reason — the record
    must carry that error, not blame a decline (v0.5.2 bug hunt)."""
    retry_cap = [
        "error: failed to commit transaction (conflicting files)",
        "somepkg: /usr/bin/x exists in filesystem",
    ]
    runner = _SeqRunner([(1, RED_CAPTURED), (1, retry_cap)])
    monkeypatch.setattr(update_official, "run_streaming", runner)
    out = update_official.run_official_update(
        _cfg(), object(), EventBus(), prompt_provider=_provider, allow_conflict_retry=True
    )
    assert any("conflicting files" in ln for ln in out.error_lines)
    assert all("declined" not in ln for ln in out.error_lines)
    assert any("are in conflict" in ln for ln in out.error_lines)  # context kept


def test_free_prompt_empty_answer_accepts_default() -> None:
    """Enter at a FREE prompt (pacman's 'Enter a selection (default=all)')
    must mean 'take the default', not cancel the whole update."""
    from archward.pacman.prompts import default_response

    assert default_response(PromptKind.FREE, "Enter a selection (default=all):") == ""
    # The runner maps the empty FREE answer to a bare newline — covered by
    # inspection of runner._run_pty (PTY-level test would need a live child).


def test_config_staleness_preflight_gate() -> None:
    """The note lands as an overridable WARN gate inside preflight_checks'
    own result list (and thus the Gates view payload)."""
    from archward.config.defaults import default_config
    from archward.models.gate import GateStatus
    from archward.pipeline.gates import preflight_checks

    results = preflight_checks(
        default_config(), EventBus(), config_stale_note="config changed on disk"
    )
    stale = [g for g in results if g.name == "config-staleness"]
    assert len(stale) == 1
    assert stale[0].status is GateStatus.WARN
    assert stale[0].can_override
