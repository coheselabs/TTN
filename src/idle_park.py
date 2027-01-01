"""Put the telescope away when the agent driving it goes silent (issue #388).

An agent's chat can stop in the middle of a run, for example at a usage limit,
and then nobody sends the park. This module decides when the NodeAgent should
send it. It only decides; src/dashboard.py reads the mount and parks it.

A park is due when all of these are true:

* a named client (X-Telescope-Client) sent a command that drives the
  telescope, and nobody has since taken over,
* nothing has been heard from that client, and the node has had no work
  running, for ``idle_s`` seconds,
* nobody holds the control lock (so a longer lock the agent asked for is
  respected),
* no schedule, imaging program, stack, centering or other work is running or
  waiting.

An unnamed client (the desktop app, the node's own pages) that drives the
telescope, or a person breaking the lock, cancels it: somebody is there.
Unattended work that nobody started from a chat never arms it.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_IDLE_S = 1200.0
MIN_IDLE_S = 60.0
#: A park that failed is tried again this much later, this many times in all.
RETRY_S = 300.0
MAX_ATTEMPTS = 3

#: POST routes that move the mount, open the arm or start work that does.
DRIVING_ROUTES = frozenset({
    "/api/slew",
    "/api/telescope/unpark",
    "/api/telescope/tracking",
    "/api/telescope/nudge",
    "/api/telescope/moveaxis",
    "/api/telescope/sync",
    "/api/arm/open",
    "/api/camera/expose",
    "/api/stack/start",
    "/api/center/run",
    "/api/focus/auto",
    "/api/safety/horizon-scan",
    "/api/imaging/run",
    "/api/schedule/run",
    "/api/schedule/resync",
})


class IdlePark:
    """Tracks who is driving and when a silent driver's scope is put away."""

    def __init__(self, *, idle_s: float = DEFAULT_IDLE_S,
                 monotonic: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.idle_s = float(idle_s)
        self._monotonic = monotonic
        self._wall = wall
        self._mutex = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._mutex:
            self._client: Optional[str] = None
            self._last = 0.0
            self._generation = 0
            self._attempts = 0
            self._not_before = 0.0
            self._last_park: Optional[dict] = None

    def configure(self, settings: Optional[dict]) -> None:
        """Apply ``control_lock.idle_park_s`` of config.yaml (0 turns it off)."""
        settings = settings if isinstance(settings, dict) else {}
        try:
            idle = float(settings.get("idle_park_s", DEFAULT_IDLE_S))
        except (TypeError, ValueError):
            idle = DEFAULT_IDLE_S
        if idle != idle:  # NaN
            idle = DEFAULT_IDLE_S
        self.idle_s = 0.0 if idle <= 0 else max(MIN_IDLE_S, idle)

    def _disarm_locked(self) -> None:
        self._client = None
        self._generation += 1

    def note(self, method: str, path: str, client: str) -> None:
        """Record one request that the control lock let through."""
        method = (method or "GET").upper()
        path = (path or "").rstrip("/") or "/"
        drives = method == "POST" and path in DRIVING_ROUTES
        with self._mutex:
            if drives and not client:
                if self._client is not None:
                    logger.info("Idle put-away cancelled: %s from an unnamed "
                                "client, so somebody else is driving", path)
                    self._disarm_locked()
                return
            if drives:
                self._client = client
            elif not client or client != self._client:
                return
            self._last = self._monotonic()
            self._generation += 1
            self._attempts = 0
            self._not_before = 0.0

    def taken_over(self, by: str) -> None:
        """Somebody broke the driver's control lock."""
        with self._mutex:
            if self._client is not None and self._client != by:
                self._disarm_locked()

    def disarm(self, ticket: dict) -> None:
        """Nothing to do for this ticket: the mount is already put away."""
        with self._mutex:
            if ticket["generation"] == self._generation:
                self._disarm_locked()

    def due(self, holder: Optional[str], busy: Optional[str]) -> Optional[dict]:
        """A ticket when the scope should be put away now, else None.

        ``holder`` is the control lock's holder and ``busy`` names any work
        that is running or waiting on the node.
        """
        with self._mutex:
            if self._client is None or self.idle_s <= 0:
                return None
            now = self._monotonic()
            if busy:
                # The idle time starts again when the work ends.
                self._last = now
                return None
            silent = now - self._last
            if holder or silent < self.idle_s or now < self._not_before:
                return None
            return {"client": self._client, "idle_s": round(silent),
                    "generation": self._generation}

    def still_due(self, ticket: dict) -> bool:
        """False if any command arrived since the ticket was given."""
        with self._mutex:
            return ticket["generation"] == self._generation

    def parked(self, ticket: dict, result: str) -> None:
        with self._mutex:
            self._last_park = {
                "at": datetime.fromtimestamp(self._wall(), timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
                "silent_client": ticket["client"],
                "idle_s": ticket["idle_s"],
                "result": result,
            }
            if ticket["generation"] == self._generation:
                self._disarm_locked()

    def failed(self, ticket: dict) -> bool:
        """Note a failed park. True when it will be tried again."""
        with self._mutex:
            if ticket["generation"] != self._generation:
                return False
            self._attempts += 1
            if self._attempts >= MAX_ATTEMPTS:
                self._disarm_locked()
                return False
            self._not_before = self._monotonic() + RETRY_S
            return True

    def notice(self) -> Optional[str]:
        """What to tell someone who is starting a run, or None when off."""
        if self.idle_s <= 0:
            return None
        return (f"If this chat stops (a usage limit, a closed app), the run "
                f"carries on and the node parks the telescope by itself once "
                f"the run has ended and nothing has been heard from the chat "
                f"for about {round(self.idle_s / 60)} minutes. Tell the person "
                f"this now.")

    def status(self) -> dict:
        with self._mutex:
            return {"idle_after_s": self.idle_s,
                    "watching": self._client if self.idle_s > 0 else None,
                    "last_park": dict(self._last_park) if self._last_park else None}
