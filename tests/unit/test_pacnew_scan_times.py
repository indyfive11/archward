"""#6f: pacman keeps the package's build time as a file's mtime, so a .pacnew
written by this update can look older than the snapshot."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from archward.pacman.pacnew import find_pacnew_files


@pytest.mark.parametrize("preexisting", [False, True], ids=["new", "overwritten_in_place"])
def test_pacnew_written_after_snapshot_with_old_mtime_is_found(tmp_path, preexisting) -> None:
    path = tmp_path / "mirrorlist.pacnew"
    if preexisting:
        path.write_text("previous\n")
        time.sleep(0.05)
    snapshot_at = time.time()
    time.sleep(0.05)
    path.write_text("from this update\n")
    built = snapshot_at - 10 * 86400
    os.utime(path, (built, built))

    assert find_pacnew_files(roots=(tmp_path,), since_epoch=snapshot_at) == [path]


def test_pacnew_left_from_before_snapshot_is_not_new(tmp_path) -> None:
    (tmp_path / "mirrorlist.pacnew").write_text("old\n")
    time.sleep(0.05)
    assert find_pacnew_files(roots=(tmp_path,), since_epoch=time.time()) == []


def test_pacnew_in_root_only_dir_is_not_dropped(monkeypatch) -> None:
    """#6h: sudo find can see into a root-only directory, but an unprivileged
    stat of what it returns cannot."""
    hidden = "/nonexistent-root-only/50-x.pacnew"

    def fake_run(argv, **kw):
        fmt = argv[argv.index("-printf") + 1] if "-printf" in argv else "%p\n"
        out = fmt.replace("%C@", "2000.5").replace("%p", hidden).replace("\\n", "\n")
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    root = (Path("/nonexistent-root-only"),)

    assert find_pacnew_files(roots=root, since_epoch=1000) == [Path(hidden)]
    assert find_pacnew_files(roots=root, since_epoch=3000) == []
    assert find_pacnew_files(roots=root) == [Path(hidden)]
