"""A saved solver path into a PyInstaller build cache must not hide the bundled solver."""
import logging
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

from alpaca import platesolve
from src import photometry
from src.commissioning import _solver_available
from src.solver_path import resolve_solver

CACHE = "Library/Application Support/pyinstaller/bincache00py31464bit/arm64/adhoc/no-entitlements"


def _exe(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    cached = _exe(tmp_path / CACHE / "astap")
    bundle = tmp_path / "_MEI123456"
    bundled = _exe(bundle / "astap")
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("PATH", str(bundle) + os.pathsep + "/nonexistent")
    return cached, bundled, bundle


def test_cached_path_yields_to_bundled_solver(layout, caplog):
    cached, bundled, _ = layout
    with caplog.at_level(logging.WARNING, logger="src.solver_path"):
        assert resolve_solver(cached) == bundled
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert cached in warnings[0] and bundled in warnings[0]


def test_cached_path_kept_when_nothing_is_bundled(layout, monkeypatch, tmp_path):
    cached, _, _ = layout
    empty = tmp_path / "_MEI_empty"
    empty.mkdir()
    monkeypatch.setattr(sys, "_MEIPASS", str(empty), raising=False)
    assert resolve_solver(cached) == cached
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert resolve_solver(cached) == cached


def test_other_explicit_paths_still_win(layout, tmp_path):
    _, bundled, _ = layout
    mine = _exe(tmp_path / "my tools" / "astap")
    assert resolve_solver(mine) == mine
    # A folder named bincache outside a pyinstaller folder is not a build cache.
    other = _exe(tmp_path / "bincache01" / "astap")
    assert resolve_solver(other) == other


def test_bundled_solver_itself_is_never_replaced(layout):
    _, bundled, _ = layout
    assert resolve_solver(bundled) == bundled
    assert resolve_solver("astap") == bundled


def test_photometry_runs_the_bundled_solver(layout):
    cached, bundled, _ = layout
    with mock.patch.object(photometry.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
        photometry._run_astap_unlocked("x.fits", 10.0, 20.0, cached, 10)
    assert run.call_args[0][0][0] == bundled


def test_centering_uses_the_bundled_solver(layout):
    cached, bundled, _ = layout
    assert platesolve.resolve_solver_path("astap", cached) == bundled


def test_centering_keeps_other_explicit_paths(layout, tmp_path):
    mine = _exe(tmp_path / "elsewhere" / "astap")
    assert platesolve.resolve_solver_path("astap", mine) == os.path.abspath(mine)


def test_commissioning_follows_the_same_rule(layout):
    cached, _, bundle = layout
    assert _solver_available(cached)
    # The bundled copy is not executable: the saved path is kept.
    (bundle / "astap").chmod(0o644)
    assert resolve_solver(cached) == cached


def test_success_logs_the_solver_path(layout, caplog):
    cached, bundled, _ = layout
    with mock.patch.object(photometry.subprocess, "run") as run, \
            caplog.at_level(logging.INFO, logger="photometry"):
        run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
        photometry._invoke_astap("x.fits", 10.0, 20.0, cached, 10, None, None)
    assert any("ASTAP plate solve succeeded" in r.getMessage() and bundled in r.getMessage()
               for r in caplog.records)
