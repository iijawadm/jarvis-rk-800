"""Risk tiers and confirmation policy.

HIGH-risk actions never execute silently. They raise a confirmation request
that the UI (and the spoken layer) must approve within a timeout.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

LOW = "low"
MEDIUM = "medium"
HIGH = "high"

# action name -> tier
TIERS: dict[str, str] = {
    "time": LOW,
    "date": LOW,
    "sysinfo": LOW,
    "open_app": LOW,
    "open_apps": LOW,
    "open_url": LOW,
    "volume_set": LOW,
    "volume_step": LOW,
    "volume_mute": LOW,
    "media_toggle": LOW,
    "media_next": LOW,
    "media_prev": LOW,
    "media_status": LOW,
    "lock": LOW,
    "screenshot": LOW,
    "screen_see": LOW,
    "desktop_task": LOW,
    "desktop_task_stop": LOW,
    "desktop_dangerous_task": MEDIUM,
    "clipboard_read": LOW,
    "clipboard_write": LOW,
    "timer": LOW,
    "adb_status": LOW,
    "adb_shot": LOW,
    "file_search": LOW,
    "window_list": LOW,
    "generate_image": LOW,
    "browser_tabs": LOW,
    "browser_read": LOW,
    "browser_click": LOW,
    "browser_type": LOW,
    "browser_task": LOW,
    "heartbeat_run": LOW,
    "heartbeat_add": LOW,
    "send_telegram_screen": LOW,
    "send_telegram_photo": LOW,
    "send_telegram_video": LOW,
    "send_telegram_media": LOW,
    "send_telegram_document": LOW,
    "wifi": HIGH,
    "bluetooth": HIGH,
    "file_delete": HIGH,
    "file_move": HIGH,
    "install_package": HIGH,
    "remove_package": HIGH,
    "shell": HIGH,
    "shutdown": HIGH,
    "reboot": HIGH,
    "suspend": HIGH,
    "screen_share_online": HIGH,
}

_DESCRIPTIONS = {
    "wifi": "turn Wi-Fi {on}",
    "bluetooth": "turn Bluetooth {on}",
    "file_delete": "delete {path}",
    "file_move": "move {src} to {dst}",
    "install_package": "install {package}",
    "remove_package": "remove {package}",
    "shell": "run shell command: {command}",
    "shutdown": "shut down the computer",
    "reboot": "reboot the computer",
    "suspend": "put the computer to sleep",
    "screen_share_online": "send a screenshot to the online model",
    "desktop_dangerous_task": "run a desktop step that can't be undone: {goal}",
}


@dataclass
class Pending:
    action: str
    slots: dict
    description: str
    created: float = field(default_factory=time.time)
    approved: bool | None = None
    event: threading.Event = field(default_factory=threading.Event)


class Confirmer:
    """Single-flight confirmation queue (one prompt at a time)."""

    def __init__(self, timeout: float = 30.0, on_request: Callable[[Pending], None] | None = None):
        self.timeout = timeout
        self.on_request = on_request
        self._lock = threading.Lock()
        self._pending: Pending | None = None

    def tier(self, action: str) -> str:
        return TIERS.get(action, MEDIUM)

    def describe(self, action: str, slots: dict) -> str:
        tmpl = _DESCRIPTIONS.get(action, action.replace("_", " "))
        formatted = {}
        for k, v in slots.items():
            if k == "on" and isinstance(v, bool):
                formatted[k] = "on" if v else "off"
            else:
                formatted[k] = v
        try:
            return tmpl.format(**formatted)
        except (KeyError, IndexError):
            return action.replace("_", " ")

    def require(self, action: str, slots: dict) -> bool:
        """Block until approved/denied/timeout. Returns True if approved."""
        p = Pending(action=action, slots=slots, description=self.describe(action, slots))
        with self._lock:
            if self._pending is not None:
                # one prompt at a time: refuse rather than queue silently
                return False
            self._pending = p
        try:
            if self.on_request:
                self.on_request(p)
            p.event.wait(self.timeout)
            return bool(p.approved)
        finally:
            with self._lock:
                self._pending = None

    def resolve(self, approved: bool) -> bool:
        with self._lock:
            p = self._pending
        if not p:
            return False
        p.approved = approved
        p.event.set()
        return True

    @property
    def pending(self) -> Pending | None:
        with self._lock:
            return self._pending
