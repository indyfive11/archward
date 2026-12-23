"""v0.5.2 F1/F2/F3 — conflict probe classification, retry trigger, error
extraction. Fixture text is REAL captured pacman 7.1 output from the live
scratch-DB rig (2026-10-30), not hand-typed: the RED case is a genuine
removal conflict, the GREEN case a genuine clean prepare declined at Proceed.
"""

from __future__ import annotations

from archward.pacman.query import ConflictProbe, _classify_probe_output, checkup_db_path
from archward.pipeline.update_official import conflict_removals, extract_error_lines

# ── real rig captures ──────────────────────────────────────────────────────

RED_OUT = """\
:: Starting full system upgrade...
resolving dependencies...
looking for conflicting packages...
:: which-2.25-1.1 and fakeconf-1-1 are in conflict
"""
RED_ERR = """\
warning: rocm-llvm: local (2:7.2.4-2.1) is newer than extra (2:7.2.4-2)
:: which-2.25-1.1 and fakeconf-1-1 are in conflict. Remove fakeconf? [y/N] error: unresolvable package conflicts detected
error: failed to prepare transaction (conflicting dependencies)
"""
GREEN_ERR = """\
warning: rocm-llvm: local (2:7.2.4-2.1) is newer than extra (2:7.2.4-2)
:: Proceed with installation? [Y/n] n
"""
LOCKED_ERR = "error: failed to init transaction (unable to lock database)\n"


# ── F1: probe classifier ───────────────────────────────────────────────────

def test_probe_blocked_on_real_conflict_output() -> None:
    probe = _classify_probe_output(RED_OUT, RED_ERR)
    assert probe.status == "blocked"
    # Deduped pair from the stdout summary line, versions stripped.
    assert probe.conflicts == (("which", "fakeconf"),)
    assert any("are in conflict" in d for d in probe.detail)
    assert any(d.startswith("error:") for d in probe.detail)


def test_probe_clean_on_real_proceed_prompt() -> None:
    probe = _classify_probe_output("Package (1) which  2.24-1  2.25-1.1", GREEN_ERR)
    assert probe.status == "clean"
    assert probe.conflicts == ()


def test_probe_clean_on_nothing_to_do() -> None:
    assert _classify_probe_output("", " there is nothing to do\n").status == "clean"


def test_probe_locked_db_is_skip_not_clean() -> None:
    """rc=1 with a locked DB must NEVER classify clean (reviewer A's false
    negative: a classifier keyed on conflict lines alone reports CLEAN here)."""
    probe = _classify_probe_output("", LOCKED_ERR)
    assert probe.status == "skip"
    assert "unable to lock database" in probe.reason


def test_probe_unrecognized_output_is_skip() -> None:
    probe = _classify_probe_output("something new pacman says", "")
    assert probe.status == "skip"


def test_checkup_db_path_empty_tmpdir(monkeypatch) -> None:
    """bash's ${TMPDIR:-/tmp} treats empty as unset; so must we."""
    monkeypatch.delenv("CHECKUPDATES_DB", raising=False)
    monkeypatch.setenv("TMPDIR", "")
    assert checkup_db_path().startswith("/tmp/checkup-db-")


def test_checkup_db_path_honors_checkupdates_db(monkeypatch) -> None:
    monkeypatch.setenv("CHECKUPDATES_DB", "/custom/db")
    assert checkup_db_path() == "/custom/db"


# ── F2: retry trigger ──────────────────────────────────────────────────────

def _captured(red_err: str = RED_ERR) -> list[str]:
    return (RED_OUT + red_err).splitlines()


def test_conflict_removals_on_real_capture() -> None:
    assert conflict_removals(_captured()) == ("fakeconf",)


def test_conflict_removals_requires_prepare_failure() -> None:
    """The Remove prompt without the prepare-failure line (or vice versa)
    must not trigger — both halves of the signature are required."""
    lines = [":: a and b are in conflict. Remove b? [y/N]"]
    assert conflict_removals(lines) == ()


def test_conflict_removals_not_fooled_by_other_failures() -> None:
    """File conflicts at commit and dep breakage contain 'conflict'/'error'
    but are NOT resolvable by answering prompts — no retry."""
    file_conflict = [
        "error: failed to commit transaction (conflicting files)",
        "pkg: /usr/bin/x exists in filesystem",
    ]
    assert conflict_removals(file_conflict) == ()
    dep_break = [
        "error: failed to prepare transaction (could not satisfy dependencies)",
        ":: installing which (2.25-1.1) breaks dependency 'which=2.24-1' required by fakedep",
    ]
    assert conflict_removals(dep_break) == ()


# ── F3: error extraction ───────────────────────────────────────────────────

def test_extract_keeps_the_glued_conflict_line() -> None:
    """The PTY/pipe stream glues 'error: unresolvable…' onto the '::' prompt
    line, which startswith('error') dropped — the EM 2026-10-30 record kept
    only the generic line and lost the WHY."""
    lines = extract_error_lines(_captured())
    assert any("are in conflict. Remove fakeconf?" in ln for ln in lines)
    assert any("failed to prepare transaction" in ln for ln in lines)


def test_extract_header_survives_long_detail_lists() -> None:
    """A 20-line breaks-dependency list must not push the error header out."""
    captured = ["error: failed to prepare transaction (could not satisfy dependencies)"]
    captured += [
        f":: installing libfoo breaks dependency 'libfoo=1' required by pkg{i}"
        for i in range(20)
    ]
    lines = extract_error_lines(captured)
    assert lines[0].startswith("error: failed to prepare transaction")
    assert len(lines) <= 8


def test_extract_never_matches_exists_in_filesystem() -> None:
    captured = ["error: failed to commit transaction (conflicting files)"] + [
        f"pkg: /usr/lib/f{i} exists in filesystem" for i in range(300)
    ]
    lines = extract_error_lines(captured)
    assert all("exists in filesystem" not in ln for ln in lines)


def test_extract_fallback_tail_unchanged() -> None:
    assert extract_error_lines(["a", "", "b", "c", "d"]) == ("b", "c", "d")


DEP_BREAK_ERR = """\
error: failed to prepare transaction (could not satisfy dependencies)
:: installing which (2.25-1.1) breaks dependency 'which=2.24-1' required by fakedep
"""


def test_probe_dep_break_is_failed_not_blocked() -> None:
    """A prepare failure with no removable-conflict pair is 'failed': no
    decision fixes it, and calling it a 'conflict needing a decision' was
    untrue (v0.5.2 bug hunt). Real fixture shape from the live rig."""
    probe = _classify_probe_output("", DEP_BREAK_ERR)
    assert probe.status == "failed"
    assert probe.conflicts == ()
    assert "could not satisfy dependencies" in probe.reason
    assert any("breaks dependency" in d for d in probe.detail)


def test_probe_detail_is_filtered() -> None:
    """Noise lines (':: Starting full system upgrade...') stay out of detail."""
    probe = _classify_probe_output(RED_OUT, RED_ERR)
    assert all("Starting full system upgrade" not in d for d in probe.detail)


def test_strip_pkgver_exact() -> None:
    from archward.pacman.query import _strip_pkgver

    assert _strip_pkgver("plasma-workspace-6.8.2-1.1") == "plasma-workspace"
    assert _strip_pkgver("qt6-3d-6.8.2-1") == "qt6-3d"
    assert _strip_pkgver("xorg-fonts-75dpi-1.0.4-4") == "xorg-fonts-75dpi"
    assert _strip_pkgver("7zip-24.08-1") == "7zip"
    assert _strip_pkgver("python-pydantic-core-3:2.46.5-1") == "python-pydantic-core"
