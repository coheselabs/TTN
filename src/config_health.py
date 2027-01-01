"""Notice a damaged config.yaml, say so in plain words, and replace it on reinstall.

The running node never rewrites a damaged file: it may be a typo the member is
half way through fixing. Only the installer replaces it, keeping a copy.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import yaml

from src.atomic_write import atomic_write_text


def problem(path: Path = Path("config.yaml")) -> str:
    """What is wrong with the settings file, or "" if it is usable or absent."""
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except OSError:
        return "cannot be read"
    except (ValueError, yaml.YAMLError):
        return "is damaged"
    if cfg is None:
        return "is empty"
    return "" if isinstance(cfg, dict) else "is damaged"


def message(path: Path = Path("config.yaml")) -> str:
    """The sentence to show a person, or "" when there is nothing to say."""
    wrong = problem(path)
    if not wrong:
        return ""
    if sys.platform == "darwin":
        fix = ("Run the Telescope Net installer again. It saves a copy of the "
               "old file and writes a fresh one.")
    else:
        fix = "Rename that file, then run the Telescope Net installer again."
    return f"The settings file (config.yaml) {wrong}: {path.resolve()}. {fix}"


def repair(template: Path, path: Path = Path("config.yaml")) -> Path | None:
    """Replace an unusable settings file from *template*; return the saved copy."""
    if not problem(path):
        return None
    # Read first: without a template the old file stays where it is.
    fresh = template.read_text(encoding="utf-8")
    saved = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    path.replace(saved)
    atomic_write_text(path, fresh.replace("ACTIVATION_CODE_PLACEHOLDER", ""))
    for file in (saved, path):
        try:
            # Either may hold keys or passwords.
            file.chmod(0o600)
        except OSError:
            pass
    return saved
