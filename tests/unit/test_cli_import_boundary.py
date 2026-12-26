"""#6b prerequisite: everything outside archward.ui must load without PySide6,
so a command-line-only package can drop the dependency."""
from __future__ import annotations

import subprocess
import sys

_PROBE = """
import importlib, pkgutil, sys

class NoQt:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("PySide6", "shiboken6"):
            raise ImportError("Qt is blocked: " + name)

sys.meta_path.insert(0, NoQt())
import archward
names = [m.name for m in pkgutil.walk_packages(archward.__path__, "archward.")]
wanted = sys.argv[1:] or [
    n for n in names
    if not n.startswith("archward.ui") and n != "archward.__main__"
]
for name in wanted:
    importlib.import_module(name)
print(len(wanted))
"""


def _probe(*modules: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _PROBE, *modules],
        capture_output=True, text=True, timeout=60,
    )


def test_non_gui_modules_import_without_qt() -> None:
    result = _probe()
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) > 30


def test_the_probe_does_block_qt() -> None:
    result = _probe("archward.ui.main_window")
    assert result.returncode != 0
    assert "Qt is blocked" in result.stderr
