#!/usr/bin/env python3
"""Minimal GNOME AppIndicator tray for JARVIS RK 800.

Real StatusNotifierItem exposing non-blocking controls for the engine service,
main window, voice mute, pause/resume, and clean shutdown.
"""
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AppIndicator3", "0.1")
from gi.repository import AppIndicator3, Gtk  # noqa: E402

APP_ID = "com.jarvis.rk800.tray"
HOME = Path.home()
STATE_DIR = Path(
    os.environ.get("XDG_STATE_HOME", str(HOME / ".local/state"))
) / "jarvis-rk-800"
LOCK_PATH = STATE_DIR / "tray.lock"
PID_PATH = STATE_DIR / "tray.pid"
ICON_PATH = HOME / ".local/share/icons/hicolor/256x256/apps/com.jarvis.rk800.png"
WRAPPER = HOME / ".local/bin/jarvis-rk-800"
CLOSE_CMD = HOME / ".local/bin/jarvis-close"


def _icon() -> str:
    return str(ICON_PATH) if ICON_PATH.exists() else "dialog-information"


def _spawn(argv: list[str]) -> None:
    try:
        subprocess.Popen(
            argv, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _run_async(argv: list[str], timeout: float = 5.0) -> None:
    def worker():
        try:
            subprocess.run(
                argv, timeout=timeout, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    threading.Thread(target=worker, daemon=True).start()


def _menu_item(label: str, callback) -> Gtk.MenuItem:
    item = Gtk.MenuItem(label=label)
    item.connect("activate", callback)
    item.show()
    return item


class JarvisTray:
    def __init__(self) -> None:
        self.indicator = AppIndicator3.Indicator.new(
            APP_ID, _icon(), AppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title("Jarvis RK 800")
        self.indicator.set_label("RK 800", "RK 800")

        menu = Gtk.Menu()
        menu.append(_menu_item("Open Jarvis", self._on_open))
        menu.append(_menu_item("Open Skydive", self._on_open_skydive))
        menu.append(_menu_item("Float Skydive Pill", self._on_skydive_pill))
        menu.append(_menu_item("Start listening", self._on_talk))
        menu.append(_menu_item("Stop speaking / listening", self._on_stop))
        menu.append(Gtk.SeparatorMenuItem.new())
        menu.append(_menu_item("Mute voice", self._on_mute))
        menu.append(_menu_item("Unmute voice", self._on_unmute))
        menu.append(_menu_item("Pause wake word", self._on_pause))
        menu.append(_menu_item("Resume wake word", self._on_resume))
        menu.append(Gtk.SeparatorMenuItem.new())
        menu.append(_menu_item("Restart service", self._on_restart))
        menu.append(_menu_item("Close Tray", self._on_close_tray))
        menu.append(_menu_item("Quit Jarvis", self._on_quit_jarvis))
        menu.show_all()
        self.indicator.set_menu(menu)

    # ------------------------------------------------------------------
    def _on_open(self, _item) -> None:
        if WRAPPER.exists():
            _spawn([str(WRAPPER), "gui"])

    def _on_open_skydive(self, _item) -> None:
        if WRAPPER.exists():
            _spawn([str(WRAPPER), "gui", "--tab", "skydive"])

    def _on_skydive_pill(self, _item) -> None:
        if WRAPPER.exists():
            _spawn([str(WRAPPER), "skydive"])

    def _on_talk(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "talk"])

    def _on_stop(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "stop"])

    def _on_mute(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "mute"])

    def _on_unmute(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "unmute"])

    def _on_pause(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "pause"])

    def _on_resume(self, _item) -> None:
        if WRAPPER.exists():
            _run_async([str(WRAPPER), "resume"])

    def _on_restart(self, _item) -> None:
        _run_async(["systemctl", "--user", "restart", "jarvis-rk-800.service"], 10)

    def _on_close_tray(self, _item) -> None:
        Gtk.main_quit()

    def _on_quit_jarvis(self, _item) -> None:
        if CLOSE_CMD.exists():
            try:
                subprocess.Popen(
                    [str(CLOSE_CMD)],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass
        else:
            _run_async(["systemctl", "--user", "stop", "--no-block", "jarvis-rk-800.service"], 5)
        Gtk.main_quit()
        os._exit(0)

    # ------------------------------------------------------------------
    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())
        signal.signal(signal.SIGINT, lambda *_: Gtk.main_quit())
        Gtk.main()


def _acquire_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.write(str(os.getpid()))
    fh.flush()
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    return fh


def main() -> int:
    lock = _acquire_lock()
    if lock is None:
        print("Jarvis tray is already running", file=sys.stderr)
        return 2
    try:
        JarvisTray().run()
    finally:
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
