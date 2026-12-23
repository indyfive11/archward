"""Tests for pacnew Take-New — v0.5.2 atomic cp/ln/rm chain with recovery.

History: v0.4.1 added a chown/chmod recovery path to the old mv-based chain.
v0.5.2 replaced the chain entirely: `mv`/`chown` are rarely in NOPASSWD
allowlists (EM incident 2026-09-09, "mv failed: sudo: no password was
provided") and cp-over-the-live-file is not atomic (a crash mid-write could
leave /etc/sudoers truncated). The new chain stages the new content into a
temp file that carries the original's attributes (`cp -aL` then `cp`), drops
the .pacnew, and swaps atomically with `ln -fT` (GNU ln renames over the
target). Symlinked originals are refused — both historic semantics (replace
the link / write through it) were wrong, and the `cp -a` backup of a symlink
is itself a link, i.e. no recovery point at all.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from archward.models.pacnew import PacnewAction, PacnewFile, PacnewRecommendation
from archward.pacman import pacnew as pacnew_mod


def _make_pacnew(tmp_path: Path) -> PacnewFile:
    original = tmp_path / "etc-sshd-config"
    pacnew_path = tmp_path / "etc-sshd-config.pacnew"
    original.write_text("Port 22\nPermitRootLogin no\n")
    pacnew_path.write_text("Port 22\nPermitRootLogin prohibit-password\n")
    return PacnewFile(
        path=pacnew_path,
        original_path=original,
        recommendation=PacnewRecommendation.REVIEW_NEEDED,
        rule_pattern=None,
        note=None,
        detected_at=datetime.now(),
    )


def _make_run_capture_stub(failures: dict[str, tuple[int, str]]):
    """Fake run_capture executing cp/rm/ln for real (unprivileged) so the
    test can verify on-disk semantics; `failures` maps a step key to
    (returncode, stderr):

      cp-backup   — cp -a  <orig> <orig.pre-archward.bak>
      cp-temp     — cp -aL <orig> <orig.archward-new>
      cp-content  — cp     <pacnew> <orig.archward-new>
      cp-recover  — cp -a  <backup> <orig>           (restore path)
      cp-plain    — cp     <pacnew> <orig>           (no-original path)
      rm-pacnew   — rm -f  <pacnew>
      rm-temp     — rm -f  <orig.archward-new>
      ln          — ln -fT <temp> <orig>
    """
    recorded: list[tuple[str, list[str]]] = []

    def classify(argv: list[str]) -> tuple[str, str, str]:
        cmd = argv[0]
        if cmd == "cp":
            src, dst = argv[-2], argv[-1]
            if dst.endswith(".pre-archward.bak"):
                return "cp-backup", src, dst
            if dst.endswith(".archward-new"):
                if "-aL" in argv:
                    return "cp-temp", src, dst
                return "cp-content", src, dst
            if src.endswith(".pre-archward.bak"):
                return "cp-recover", src, dst
            return "cp-plain", src, dst
        if cmd == "rm":
            target = argv[-1]
            if target.endswith(".archward-new"):
                return "rm-temp", "", target
            return "rm-pacnew", "", target
        if cmd == "ln":
            return "ln", argv[-2], argv[-1]
        return cmd, "", ""

    def stub(argv, *, strategy):
        key, src, dst = classify(list(argv))
        recorded.append((key, list(argv)))
        if key in failures:
            code, err = failures[key]
            return code, "", err
        if key.startswith("cp"):
            if not os.path.exists(src):
                return 1, "", f"cp: cannot stat '{src}': No such file or directory"
            shutil.copyfile(src, dst)
        elif key.startswith("rm"):
            Path(dst).unlink(missing_ok=True)
        elif key == "ln":
            os.replace(src, dst)  # same observable effect as GNU ln -fT's rename
            shutil.copyfile(dst, src)  # keep the temp name alive like a hard link
        return 0, "", ""

    return stub, recorded


def test_happy_path_atomic_chain(tmp_path, monkeypatch) -> None:
    """Success: new content live, .pacnew gone, temp cleaned, backup kept.
    The .pacnew is removed only AFTER the swap (v0.5.2 bug hunt: removing it
    before made the temp the only copy of the new content)."""
    pf = _make_pacnew(tmp_path)
    new_content = pf.path.read_text()

    stub, recorded = _make_run_capture_stub(failures={})
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    pacnew_mod._apply_take_new(pf, strategy=MagicMock())

    assert pf.original_path.read_text() == new_content
    assert not pf.path.exists()
    assert not pf.original_path.with_suffix(
        pf.original_path.suffix + ".archward-new"
    ).exists()
    backup = pf.original_path.with_suffix(pf.original_path.suffix + ".pre-archward.bak")
    assert backup.exists()
    keys = [k for k, _ in recorded]
    assert keys == [
        "cp-backup", "rm-temp", "cp-temp", "cp-content", "ln", "rm-pacnew", "rm-temp",
    ]
    assert keys.index("ln") < keys.index("rm-pacnew")
    # No non-allowlisted verbs anywhere in the chain (the 2026-09-09 class).
    assert all(argv[0] in ("cp", "rm", "ln") for _, argv in recorded)


def test_real_binaries_preserve_mode_and_atomicity(tmp_path) -> None:
    """Run the REAL cp/ln/rm chain unprivileged: mode 600 survives and the
    stub's divergences from GNU ln -fT can't hide a regression (v0.5.2 bug
    hunt: the stub never modeled attribute preservation)."""
    import os

    class _NoopStrategy:
        def argv_prefix(self):
            return []

        def env(self):
            return {}

        def warmup(self):
            return True

    original = tmp_path / "sshd_config"
    original.write_text("OLD\n")
    os.chmod(original, 0o600)
    pacnew_path = tmp_path / "sshd_config.pacnew"
    pacnew_path.write_text("NEW\n")
    pf = PacnewFile(
        path=pacnew_path,
        original_path=original,
        recommendation=PacnewRecommendation.REVIEW_NEEDED,
        rule_pattern=None,
        note=None,
        detected_at=datetime.now(),
    )

    pacnew_mod._apply_take_new(pf, strategy=_NoopStrategy())

    st = os.stat(original)
    assert original.read_text() == "NEW\n"
    assert st.st_mode & 0o777 == 0o600
    assert not pacnew_path.exists()
    assert not (tmp_path / "sshd_config.archward-new").exists()


def test_content_cp_failure_leaves_live_file_untouched(tmp_path, monkeypatch) -> None:
    """A failure writing the TEMP file aborts with the live file untouched —
    the new chain's whole point versus cp-over-live."""
    pf = _make_pacnew(tmp_path)
    original_content = pf.original_path.read_text()

    stub, _ = _make_run_capture_stub(
        failures={"cp-content": (1, "cp: simulated ENOSPC")}
    )
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    with pytest.raises(RuntimeError, match="live file untouched"):
        pacnew_mod._apply_take_new(pf, strategy=MagicMock())
    assert pf.original_path.read_text() == original_content
    assert pf.path.exists()  # .pacnew still there for a retry


def test_swap_failure_keeps_pacnew_and_live_file(tmp_path, monkeypatch) -> None:
    """ln -fT is atomic: a failure means the live file was never touched, so
    NOTHING is restored, and the .pacnew must survive for a retry (v0.5.2
    bug hunt: the old failure path deleted the only copy of the new content
    and rewrote an intact live file)."""
    pf = _make_pacnew(tmp_path)
    original_content = pf.original_path.read_text()
    new_content = pf.path.read_text()

    stub, recorded = _make_run_capture_stub(failures={"ln": (1, "ln: simulated failure")})
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    with pytest.raises(RuntimeError, match="live file untouched"):
        pacnew_mod._apply_take_new(pf, strategy=MagicMock())
    assert pf.original_path.read_text() == original_content
    assert pf.path.read_text() == new_content  # the retry source survives
    assert "cp-recover" not in [k for k, _ in recorded]  # nothing to restore


def test_rm_pacnew_failure_after_swap_is_nonfatal(tmp_path, monkeypatch) -> None:
    """The .pacnew is dropped only after the swap: a failure there leaves the
    NEW content live and reports the leftover for manual removal."""
    pf = _make_pacnew(tmp_path)
    new_content = pf.path.read_text()

    stub, recorded = _make_run_capture_stub(
        failures={"rm-pacnew": (1, "rm: simulated failure")}
    )
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    with pytest.raises(RuntimeError, match="re-detected"):
        pacnew_mod._apply_take_new(pf, strategy=MagicMock())
    assert pf.original_path.read_text() == new_content
    assert "ln" in [k for k, _ in recorded]


def test_symlink_original_refused(tmp_path, monkeypatch) -> None:
    """A symlinked original (the /etc/resolv.conf class) is refused up front:
    nothing is executed, the message says to resolve manually."""
    real = tmp_path / "stub-resolv.conf"
    real.write_text("nameserver 127.0.0.53\n")
    link = tmp_path / "resolv.conf"
    link.symlink_to(real)
    pacnew_path = tmp_path / "resolv.conf.pacnew"
    pacnew_path.write_text("nameserver 1.1.1.1\n")
    pf = PacnewFile(
        path=pacnew_path,
        original_path=link,
        recommendation=PacnewRecommendation.REVIEW_NEEDED,
        rule_pattern=None,
        note=None,
        detected_at=datetime.now(),
    )

    stub, recorded = _make_run_capture_stub(failures={})
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    with pytest.raises(RuntimeError, match="symlink"):
        pacnew_mod._apply_take_new(pf, strategy=MagicMock())
    assert recorded == []
    assert real.read_text() == "nameserver 127.0.0.53\n"
    assert link.is_symlink()


def test_no_original_falls_back_to_plain_copy(tmp_path, monkeypatch) -> None:
    """No original on disk: the backup cp reports 'No such file' and the chain
    degrades to cp-into-place + rm (perms become the .pacnew's, as the old
    mv fallback did)."""
    pf = _make_pacnew(tmp_path)
    new_content = pf.path.read_text()
    pf.original_path.unlink()

    stub, recorded = _make_run_capture_stub(failures={})
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    pacnew_mod._apply_take_new(pf, strategy=MagicMock())

    assert pf.original_path.read_text() == new_content
    assert not pf.path.exists()
    keys = [k for k, _ in recorded]
    assert keys == ["cp-backup", "cp-plain", "rm-pacnew"]


def test_stale_temp_is_cleared_before_copy(tmp_path, monkeypatch) -> None:
    """A leftover .archward-new from an earlier partial run (it may hard-link
    the live file; cp refuses 'same file') is removed before step 2."""
    pf = _make_pacnew(tmp_path)
    stale = pf.original_path.with_suffix(pf.original_path.suffix + ".archward-new")
    stale.write_text("stale\n")

    stub, recorded = _make_run_capture_stub(failures={})
    monkeypatch.setattr("archward.pacman.runner.run_capture", stub)

    pacnew_mod._apply_take_new(pf, strategy=MagicMock())
    keys = [k for k, _ in recorded]
    assert keys[0] == "cp-backup" and keys[1] == "rm-temp"
    assert pf.original_path.read_text() == "Port 22\nPermitRootLogin prohibit-password\n"
