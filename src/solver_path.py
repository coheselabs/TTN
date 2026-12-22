"""Locate a plate-solver executable the way both commissioning and the
photometry pipeline need it: one resolver, so a "solver found" report always
means the solver call can actually launch it."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import sys
from pathlib import Path
from typing import Optional

SOLVER_DIRS = (
    str(Path.home() / "Applications/ASTAP.app/Contents/MacOS"),
    "/Applications/ASTAP.app/Contents/MacOS",
    "/usr/local/bin", "/opt/homebrew/bin", "/opt/astap", "/usr/local/opt/astap",
)


logger = logging.getLogger(__name__)

# Commissioning re-checks the solver every 10 s, so the build-cache warning is
# logged once per process for each (configured, bundled) pair.
_warned_cache_paths: set = set()
_warned_lock = threading.Lock()


def _in_pyinstaller_build_cache(path: Path) -> bool:
    """True for a file under .../pyinstaller/bincache*/... (PyInstaller's cache
    of binaries it processed while building; a leftover there is not an install)."""
    parts = path.parts
    return any(parts[i] == "pyinstaller" and parts[i + 1].startswith("bincache")
               for i in range(len(parts) - 1))


def _bundled_solver(name: str) -> Optional[str]:
    """The runnable solver of this name shipped inside the frozen app, if any."""
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass or Path(name).name != name:
        return None
    candidate = Path(meipass) / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def resolve_solver(solver: str) -> Optional[str]:
    """Return a runnable path for ``solver``, or None if it cannot be found.

    Besides PATH, looks in the frozen bundle and the usual install locations: a
    Finder-launched app gets a minimal PATH, so ``which astap`` fails even when
    ASTAP is installed or shipped inside the app.
    """
    if not solver:
        return None
    solver = str(solver)
    explicit = Path(solver).expanduser()
    if explicit.is_file():
        # A config saved with the full path of a build-cache leftover keeps
        # launching that file across updates, even though the app ships its
        # own solver. Prefer the bundled copy; any other explicit path wins.
        if _in_pyinstaller_build_cache(explicit):
            bundled = _bundled_solver(explicit.name)
            if bundled and Path(bundled).resolve() != explicit.resolve():
                pair = (str(explicit), bundled)
                with _warned_lock:
                    first_time = pair not in _warned_cache_paths
                    _warned_cache_paths.add(pair)
                if first_time:
                    logger.warning(
                        "Configured solver %s is inside a PyInstaller build cache; "
                        "using the bundled solver %s instead",
                        explicit, bundled,
                    )
                return bundled
        return str(explicit)
    found = shutil.which(solver)
    if found:
        return found
    if Path(solver).name != solver:
        return None
    dirs = list(SOLVER_DIRS)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.insert(0, meipass)
    for d in dirs:
        candidate = Path(d) / solver
        if candidate.is_file():
            return str(candidate)
    return None
