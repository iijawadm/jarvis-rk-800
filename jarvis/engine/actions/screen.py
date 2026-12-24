"""Screen capture through the XDG desktop portal (no bypassing permissions).

On-demand only by default. Images are held in memory; nothing is written to
disk unless the caller asks to keep it.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from ... import paths


class PortalError(RuntimeError):
    pass


def capture(interactive: bool = False, keep: bool = False) -> tuple[bool, str, Path | None]:
    """Take one screenshot via org.freedesktop.portal.Screenshot.

    Returns (ok, message, path_or_None). If keep=False the file is a temporary
    path that the caller should delete after use.
    """
    try:
        import jeepney  # noqa: F401
    except ImportError:
        return False, "Screen capture needs the 'jeepney' package (pip install jeepney).", None

    try:
        path = _portal_screenshot(interactive=interactive)
    except PortalError as exc:
        return False, str(exc), None

    if not keep:
        return True, "Captured the screen.", Path(path)
    paths.SHOT_DIR.mkdir(parents=True, exist_ok=True)
    dest = paths.SHOT_DIR / f"shot-{time.strftime('%Y%m%d-%H%M%S')}.png"
    try:
        Path(path).replace(dest)
    except OSError:
        dest = Path(path)
    return True, f"Saved screenshot to {dest}.", dest


def _portal_screenshot(interactive: bool) -> str:
    import urllib.parse
    from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    conn = open_dbus_connection(bus="SESSION")
    try:
        portal = DBusAddress(
            "/org/freedesktop/portal/desktop",
            bus_name="org.freedesktop.portal.Desktop",
            interface="org.freedesktop.portal.Screenshot",
        )

        # subscribe to the Response signal before calling
        conn.send_and_get_reply(
            new_method_call(
                DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                            interface="org.freedesktop.DBus"),
                "AddMatch",
                "s",
                ("type='signal',interface='org.freedesktop.portal.Request'",),
            )
        )

        reply = conn.send_and_get_reply(
            new_method_call(portal, "Screenshot", "sa{sv}", ("", {"interactive": ("b", interactive)}))
        )
        if reply.header.message_type is MessageType.error:
            raise PortalError(f"portal refused: {reply.body}")

        request_path = reply.body[0]
        deadline = time.time() + 60
        while time.time() < deadline:
            msg = conn.receive(timeout=2)
            if msg is None:
                continue
            if msg.header.message_type is MessageType.signal:
                if msg.header.fields.get(HeaderFields.path) != request_path:
                    continue
                if msg.header.fields.get(HeaderFields.member) != "Response":
                    continue
                code, results = msg.body
                if code != 0:
                    raise PortalError(f"portal refused (code={code})")
                raw_uri = results.get("uri", "")
                if isinstance(raw_uri, tuple) and len(raw_uri) == 2:
                    raw_uri = raw_uri[1]
                uri = str(raw_uri or "")
                if not uri:
                    raise PortalError("portal returned no file")
                return urllib.parse.unquote(uri.removeprefix("file://"))
    finally:
        conn.close()

    raise PortalError("portal timed out waiting for the screenshot")


def cleanup(path: Path | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def describe_capability() -> tuple[bool, str]:
    """Cheap capability probe for the settings UI / tests."""
    try:
        import jeepney  # noqa: F401
    except ImportError:
        return False, "jeepney missing"
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False, "no session bus"
    return True, "portal screenshot available (prompts on first use)"
