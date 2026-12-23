"""Unit-test hermeticity fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _stub_conflict_probe(monkeypatch):
    """Never let a unit test run the real fakeroot conflict probe (v0.5.2).

    risk.preview_transaction calls pq.probe_conflicts(); unstubbed it would
    spawn `fakeroot pacman -Su` against whatever checkupdates DB happens to
    exist on the test machine — nondeterministic, and it could flip tests on
    a real pending conflict. Tests that exercise probe behavior re-patch
    this with their own ConflictProbe.
    """
    from archward.pacman import query as pq

    monkeypatch.setattr(
        pq,
        "probe_conflicts",
        lambda extra_args=(): pq.ConflictProbe(status="skip", reason="stubbed in unit tests"),
    )
