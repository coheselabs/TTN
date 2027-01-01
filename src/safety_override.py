"""Owner-enabled safety override: 24 hours with no safety refusals.

While it is on, the sun/twilight stop, the horizon mask and any earlier
stand-down no longer refuse or park anything. It is off unless the owner types
the confirmation phrase, it ends by itself after 24 hours, and a new stand-down
ends it early. The expiry is saved to disk so a restart neither extends it nor
silently drops it.
"""

import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

DURATION_S = 24 * 3600
CONFIRMATION_PHRASE = "I ACCEPT THE RISK"
DEFAULT_PATH = "safety_override.json"

WARNING = (
    "DANGER: this turns off the telescope's safety refusals for 24 hours.\n"
    "- The daylight stop is off. The telescope can point at the Sun. That can "
    "permanently destroy the sensor and optics and can START A FIRE.\n"
    "- Never look through or stand in front of the optics while they can see "
    "the Sun.\n"
    "- The horizon mask is off. The telescope can be driven into walls, trees "
    "or its own limits.\n"
    "- Scheduled and automatic runs also go ahead unchecked, with nobody "
    "watching.\n"
    "Any damage is at your own risk. Standing the telescope down ends the "
    "override at once."
)


class SafetyOverride:
    def __init__(self, path: str = DEFAULT_PATH, clock=time.time):
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._until = self._load()

    def _load(self) -> float:
        try:
            with open(self._path, encoding="utf-8") as fh:
                until = float(json.load(fh)["until"])
        except FileNotFoundError:
            return 0.0
        except Exception as exc:
            logger.warning("Safety override file unreadable — override off: %s", exc)
            return 0.0
        # A file claiming more than one full window is not one we wrote.
        return until if until <= self._clock() + DURATION_S else 0.0

    def active(self) -> bool:
        with self._lock:
            return self._clock() < self._until

    def enable(self, confirmation: str) -> None:
        """Turn the override on. Raises ValueError without the exact phrase."""
        if confirmation != CONFIRMATION_PHRASE:
            raise ValueError(f'confirmation must be exactly "{CONFIRMATION_PHRASE}"')
        with self._lock:
            until = self._clock() + DURATION_S
            tmp = f"{self._path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"until": until}, fh)
            os.replace(tmp, self._path)
            self._until = until
        logger.critical("SAFETY OVERRIDE ON for 24h: owner accepted damage and fire risk")

    def disable(self, reason: str) -> bool:
        """Turn the override off. Returns True if it was on."""
        with self._lock:
            was_on = self._clock() < self._until
            self._until = 0.0
            try:
                os.remove(self._path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.error("Could not remove safety override file: %s", exc)
        if was_on:
            logger.warning("Safety override OFF (%s)", reason)
        return was_on

    def status(self) -> dict:
        with self._lock:
            left = self._until - self._clock()
            on = left > 0
            return {
                "active": on,
                "expires_at": self._until if on else None,
                "remaining_s": int(left) if on else 0,
            }
