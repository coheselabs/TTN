"""Who parked the telescope or closed its arm, and why (issue #384).

A scope was found parked with its arm closed in the middle of a stack, and
nothing could say who or what had done it. Every park or close the node
commands is recorded here with its source, reason and requester, and a mount
that turns up parked with no command from the node is recorded as
``external``. The history is kept on disk, so it outlives a restart and the
safety latch that caused a park.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from src import telemetry
from src.atomic_write import atomic_write_text

logger = logging.getLogger("park_log")

#: A mount may report closed a while after the command returns (a cover
#: device answers before the arm has moved).
OWN_COMMAND_GRACE_S = 120.0
_HISTORY_SIZE = 20

# Reentrant: the safety manager parks from signal handlers, which can
# interrupt a thread that already holds this lock.
_lock = threading.RLock()
_history: deque = deque(maxlen=_HISTORY_SIZE)
_path: Optional[Path] = None
_in_flight = 0
_last_command_done: Optional[float] = None
_mount_closed: Optional[bool] = None


def load(path: str = "logs/park_history.json") -> None:
    """Keep the history in *path*, starting with what is already there."""
    global _path
    with _lock:
        _path = Path(path)
        try:
            saved = json.loads(_path.read_text(encoding="utf-8"))
            _history.extendleft(reversed(
                [e for e in saved if isinstance(e, dict)]))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Could not read the park history: %s", exc)


def _save() -> None:
    if _path is None:
        return
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(str(_path), json.dumps(list(_history), indent=1))
    except Exception as exc:  # noqa: BLE001 - never block a park
        logger.warning("Could not save the park history: %s", exc)


def begin(source: str, reason: str, actor: str = "",
          action: str = "park") -> dict:
    """Record a park or close about to be commanded. Pair with :func:`finish`."""
    global _in_flight
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "unix": round(time.time(), 3),
        "action": action,
        "source": source,
        "reason": str(reason)[:300],
        "actor": str(actor)[:160],
        "result": "pending",
    }
    with _lock:
        _in_flight += 1
        _history.append(entry)
        _save()
    logger.warning("%s commanded by %s%s: %s", action, source,
                   f" ({actor})" if actor else "", reason)
    return entry


def finish(entry: dict, result: object = None) -> None:
    """Record what the command did."""
    global _in_flight, _last_command_done
    with _lock:
        entry["result"] = (result if isinstance(result, str) and result
                           else "done")[:300]
        _in_flight = max(0, _in_flight - 1)
        _last_command_done = time.monotonic()
        _save()
    telemetry.event("mount_" + entry["action"], severity="info",
                    detail={k: entry[k] for k in
                            ("source", "reason", "actor", "result")})


@contextmanager
def commanded(source: str, reason: str, actor: str = "",
              action: str = "park") -> Iterator[dict]:
    """Record the park or close made in the body.

    Set ``entry["result"]`` in the body to say what happened; an exception is
    recorded as a failure and re-raised.
    """
    entry = begin(source, reason, actor, action)
    try:
        yield entry
    except BaseException as exc:
        finish(entry, f"failed: {exc}")
        raise
    result = entry["result"]
    finish(entry, None if result == "pending" else result)


def observe(closed: Optional[bool]) -> None:
    """Note whether the mount reads parked or its arm closed.

    A change to closed that no command of this node explains is recorded as
    ``external``. ``None`` (unknown) is ignored.
    """
    global _mount_closed
    if closed is None:
        return
    with _lock:
        was, _mount_closed = _mount_closed, closed
        if was is not False or not closed or _in_flight:
            return
        if (_last_command_done is not None
                and time.monotonic() - _last_command_done < OWN_COMMAND_GRACE_S):
            return
        reason = ("the mount reports parked or its arm closed, and this node "
                  "sent no park or close command. Possible senders: the "
                  "Seestar app, the telescope's firmware, or another program "
                  "talking to the telescope directly.")
        entry = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "unix": round(time.time(), 3),
            "action": "park", "source": "external", "reason": reason,
            "actor": "", "result": "observed",
        }
        _history.append(entry)
        _save()
    telemetry.event("mount_parked_externally", severity="warning",
                    detail={"reason": reason})


def forget_mount() -> None:
    """The telescope was disconnected: its last state no longer applies."""
    global _mount_closed
    with _lock:
        _mount_closed = None


def history(n: int = _HISTORY_SIZE) -> list[dict]:
    """The last *n* parks and closes, newest last."""
    with _lock:
        return [dict(e) for e in list(_history)[-n:]]


def latest() -> Optional[dict]:
    with _lock:
        return dict(_history[-1]) if _history else None


def recent_summary(max_age_s: float = 300.0) -> str:
    """One line about a park in the last *max_age_s* seconds, or ""."""
    last = latest()
    if last is None or time.time() - float(last.get("unix") or 0) > max_age_s:
        return ""
    who = last["source"] + (f", {last['actor']}" if last.get("actor") else "")
    return f"{last['action']} at {last['at']} by {who}: {last['reason']}"


def reset_for_tests() -> None:
    global _path, _in_flight, _last_command_done, _mount_closed
    with _lock:
        _history.clear()
        _path = None
        _in_flight = 0
        _last_command_done = None
        _mount_closed = None
