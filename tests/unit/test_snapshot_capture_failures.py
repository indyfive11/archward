"""#6d: a config directory that exists but could not be captured must not be
reported as a clean, complete snapshot."""
from __future__ import annotations

from pathlib import Path

import pytest

from archward.config.defaults import default_config
from archward.config.loader import merge_partial
from archward.events import EventBus, PhaseStatus
from archward.pipeline import snapshot as snap


def _take(tmp_path, monkeypatch, failing: str | None):
    def run_capture(argv, **kw):
        if failing and any(a.endswith(failing) for a in argv):
            return 1, "", "sudo: a password is required"
        if argv[0] in ("cp", "tar"):
            dst = Path(argv[-1] if argv[0] == "cp" else argv[2])
            assert dst.is_relative_to(tmp_path), argv
            dst.write_text("x")
        return 0, "", ""

    def packages(root, cfg):
        (root / "packages").mkdir(parents=True)
        (root / "packages" / "all.txt").write_text("pacman 7\n")
        return {}

    monkeypatch.setattr("archward.pacman.runner.run_capture", run_capture)
    monkeypatch.setattr(snap, "_gather_packages", packages)
    for name in ("_gather_network", "_gather_system", "_capture_pacnew_baseline"):
        monkeypatch.setattr(snap, name, lambda *a: None)
    monkeypatch.setattr(snap, "_gather_services", lambda *a: {})

    base = default_config()
    cfg = merge_partial(
        base, general=base.general.model_copy(update={"snapshot_dir": tmp_path})
    )
    events = []
    bus = EventBus()
    bus.subscribe(events.append)
    snap.take_snapshot(cfg, object(), bus, snapshot_id="s")
    return events[-1]


@pytest.mark.skipif(not Path("/etc/sudoers.d").exists(), reason="needs /etc/sudoers.d")
def test_failed_capture_is_a_named_warning(tmp_path, monkeypatch) -> None:
    done = _take(tmp_path, monkeypatch, "etc/sudoers.d")
    assert done.status is PhaseStatus.WARN
    assert "/etc/sudoers.d" in done.message


def test_clean_capture_still_passes(tmp_path, monkeypatch) -> None:
    done = _take(tmp_path, monkeypatch, None)
    assert done.status is PhaseStatus.PASS
    assert "NOT captured" not in done.message
