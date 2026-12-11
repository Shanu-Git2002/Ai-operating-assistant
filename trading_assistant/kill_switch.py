"""
Persistent emergency kill switch.

State lives in SQLite, so an engaged switch survives a crash or restart — the
app comes back up halted, not trading. Anyone may ENGAGE it (voice, AI, UI,
the engine itself). Only a human through the UI may RESET it.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from .storage import Storage

_KEY = "kill_switch"
# Sources allowed to reset. Voice and AI are deliberately absent: "start
# trading again" must never be something a misheard sentence can do.
RESET_SOURCES = {"ui", "dashboard", "cli"}


class KillSwitch:
    def __init__(self, storage: Storage):
        self._s = storage
        self._lock = threading.Lock()

    def _state(self) -> dict:
        raw = self._s.get_config(_KEY)
        try:
            return json.loads(raw) if raw else {"engaged": False}
        except Exception:
            # Unreadable state is treated as engaged: fail closed.
            return {"engaged": True, "reason": "kill switch state unreadable"}

    @property
    def engaged(self) -> bool:
        return bool(self._state().get("engaged"))

    def status(self) -> dict:
        return self._state()

    def engage(self, reason: str, source: str, now: datetime) -> None:
        with self._lock:
            state = {"engaged": True, "reason": reason, "source": source, "at": now.isoformat()}
            self._s.set_config(_KEY, json.dumps(state), now)
            self._s.risk_event(now, "KILL_SWITCH_ENGAGED", state, severity="CRITICAL")
            self._s.audit(now, source, "kill_switch.engage", {"reason": reason})

    def reset(self, reason: str, source: str, now: datetime) -> None:
        if source not in RESET_SOURCES:
            self._s.audit(now, source, "kill_switch.reset_denied", {"reason": reason})
            raise PermissionError(f"The kill switch cannot be reset from '{source}'.")
        with self._lock:
            state = {"engaged": False, "reason": reason, "source": source, "at": now.isoformat()}
            self._s.set_config(_KEY, json.dumps(state), now)
            self._s.audit(now, source, "kill_switch.reset", {"reason": reason})
