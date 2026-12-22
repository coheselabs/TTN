"""The build-cache solver warning is logged once per process for each path pair."""
import logging
import os
import sys
from pathlib import Path

import pytest

from src import solver_path
from src.commissioning import _solver_available
from src.solver_path import resolve_solver

CACHE = "Library/Application Support/pyinstaller/bincache00py31464bit/arm64/adhoc/no-entitlements"


def _exe(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "src.solver_path" and "build cache" in r.getMessage()]


@pytest.fixture
def layout(tmp_path, monkeypatch):
    bundle = tmp_path / "_MEI00002f4f33DzsY"
    bundled = _exe(bundle / "astap")
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("PATH", str(bundle) + os.pathsep + "/nonexistent")
    monkeypatch.setattr(solver_path, "_warned_cache_paths", set(), raising=False)
    return tmp_path, bundled


def test_repeated_polling_warns_once_and_keeps_choosing_bundled(layout, caplog):
    tmp_path, bundled = layout
    cached = _exe(tmp_path / CACHE / "astap")
    with caplog.at_level(logging.WARNING, logger="src.solver_path"):
        results = [resolve_solver(cached) for _ in range(5)]
        # commissioning polls the same resolver every 10 s
        results += [bundled if _solver_available(cached) else None for _ in range(3)]
    assert results == [bundled] * 8
    assert len(_warnings(caplog)) == 1
    assert cached in _warnings(caplog)[0] and bundled in _warnings(caplog)[0]


def test_each_distinct_pair_warns_once(layout, caplog):
    tmp_path, bundled = layout
    first = _exe(tmp_path / CACHE / "astap")
    second = _exe(tmp_path / "other" / CACHE / "astap")
    with caplog.at_level(logging.WARNING, logger="src.solver_path"):
        for _ in range(3):
            assert resolve_solver(first) == bundled
            assert resolve_solver(second) == bundled
    msgs = _warnings(caplog)
    assert len(msgs) == 2
    assert sum(first in m for m in msgs) == 1 and sum(second in m for m in msgs) == 1
