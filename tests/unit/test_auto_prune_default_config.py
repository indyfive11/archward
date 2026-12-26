"""#6g: services.auto_prune must work when no --profile is given (config_path
is None), for both the pipeline and `archward verify`."""
from __future__ import annotations

import argparse
import threading
from datetime import datetime

import pytest

from archward.cli_subcommands import verify as verify_cmd
from archward.config.defaults import default_config
from archward.config.loader import default_config_path, load_config, merge_partial, write_config
from archward.events import EventBus
from archward.models.config import ServicesConfig
from archward.models.update import RiskLevel
from archward.pipeline import pipeline as pl
from archward.pipeline import verify_phase
from tests.unit.test_pipeline_orchestration import _pending, _Recorder, _Strategy, _wire
from tests.unit.test_verify_plugins import _make_snapshot


@pytest.fixture
def stale_default_config(tmp_path, monkeypatch):
    """A throwaway default config.toml listing one live and one vanished unit."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(verify_phase, "_discover_plugin_checkers", lambda: [])
    monkeypatch.setattr(verify_phase.services, "unit_exists", lambda u: u != "ghost.service")
    monkeypatch.setattr(verify_phase.services, "active_status", lambda u: 0)

    def _make(auto_prune: bool):
        path = default_config_path()
        assert path.is_relative_to(tmp_path)
        cfg = merge_partial(
            default_config(),
            services=ServicesConfig(
                to_verify=("good.service", "ghost.service"), auto_prune=auto_prune
            ),
        )
        write_config(cfg, path)
        return cfg, path

    return _make


def _run_pipeline(cfg, monkeypatch):
    real_run_verify = verify_phase.run_verify
    _wire(monkeypatch, _Recorder(), pending=_pending(("zlib", RiskLevel.LOW)))
    monkeypatch.setattr(pl.verify_phase, "run_verify", real_run_verify)
    return pl.run_pipeline(
        cfg, _Strategy(), EventBus(), pl.Mode.AUTO,
        cancel_event=threading.Event(), prompter=pl.AutoYesPrompter(),
        config_path=None,
    )


def _run_cli_verify(cfg, monkeypatch, tmp_path):
    snap = _make_snapshot(tmp_path)
    monkeypatch.setattr(verify_cmd, "build_config", lambda p: cfg)
    monkeypatch.setattr(verify_cmd, "latest_snapshot", lambda d: (tmp_path, 0))
    monkeypatch.setattr(verify_cmd, "validate_snapshot", lambda p: [])
    monkeypatch.setattr(verify_cmd, "load_snapshot_from_disk", lambda p: snap)
    monkeypatch.setattr(verify_cmd, "build_sudo_strategy", lambda c: _Strategy())
    monkeypatch.setattr(verify_cmd.notify, "notify_completion", lambda *a, **k: None)
    verify_cmd.cmd_verify(argparse.Namespace(snapshot=None), None)


@pytest.mark.parametrize("front", ["pipeline", "cli_verify"])
@pytest.mark.parametrize(
    ("auto_prune", "expected"),
    [(True, ("good.service",)), (False, ("good.service", "ghost.service"))],
)
def test_auto_prune_on_default_config(
    stale_default_config, monkeypatch, tmp_path, front, auto_prune, expected
) -> None:
    cfg, path = stale_default_config(auto_prune)
    if front == "pipeline":
        result = _run_pipeline(cfg, monkeypatch)
        assert result.config_rewritten is auto_prune
    else:
        _run_cli_verify(cfg, monkeypatch, tmp_path)
    assert load_config(path).services.to_verify == expected
