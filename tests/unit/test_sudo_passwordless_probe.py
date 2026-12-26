"""#6c: a box that allows only specific commands without a password (pacman,
but not `true`) must not be reported as having no passwordless sudo."""
from __future__ import annotations

import subprocess

import pytest

from archward.cli_subcommands import doctor
from archward.privilege import sudo


def _fake_sudo(allowed: set[str]):
    def run(argv, **kw):
        assert argv[:2] == ["sudo", "-n"], argv
        return subprocess.CompletedProcess(argv, 0 if argv[2] in allowed else 1, b"", b"")

    return run


@pytest.mark.parametrize(
    ("allowed", "expected"),
    [({"/usr/bin/pacman"}, True), ({"true", "/usr/bin/pacman"}, True), (set(), False)],
)
def test_warmup_and_doctor_see_per_command_nopasswd(monkeypatch, allowed, expected) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_sudo(allowed))
    monkeypatch.setattr(doctor.shutil, "which", lambda b: "/usr/bin/sudo")

    assert sudo.AskpassStrategy(None).warmup() is expected

    holder = {"ok": False}
    (row,) = doctor._sudo_rows(holder)
    assert holder["ok"] is expected
    assert ("passwordless" in row.message) is expected
