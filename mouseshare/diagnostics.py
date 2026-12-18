"""Process-local Remote Actions diagnostics. Never serialize whole settings, events or exceptions."""
import errno
import json
import os
import platform
import re
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import PureWindowsPath
from urllib.parse import urlsplit

from . import __version__
from .elevation import is_elevated

MODIFIER_IDS = frozenset(range(224, 232))
# Exclude printable positions, including space and the numeric keypad.
KEYS = MODIFIER_IDS | {40, 41, 42, 43, 57, 83, 88, 101} | frozenset(range(58, 83))
BUTTONS = frozenset({3, 4, 5})
WINDOWS_KEYS = (frozenset(range(0x70, 0x7C)) | frozenset(range(0xA0, 0xA6))
                | frozenset(range(0x21, 0x29)) | {8, 9, 13, 16, 17, 18, 19, 20, 27, 44, 45, 46,
                                                 0x5B, 0x5C, 0x5D, 0x90, 0x91})


def candidate(kind, code):
    return (kind == "key" and code in KEYS) or (kind == "button" and code in BUTTONS)


def trigger_fields(kind, code):
    if not candidate(kind, code):
        return {"kind": "redacted"}
    return {"hid" if kind == "key" else "button": code}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _target(action, value):
    if action == "launch_app":
        return PureWindowsPath(value).name
    try:
        url = urlsplit(value)
        host = url.hostname
        if url.scheme in ("https", "http") and host:
            if ":" in host:
                host = f"[{host}]"
            port = f":{url.port}" if url.port else ""
            return f"{url.scheme}://{host}{port}{url.path}"
    except ValueError:
        pass
    return "[redacted]"


def _rule(index, rule):
    trigger = rule["trigger"]
    fields = trigger_fields(trigger["kind"], trigger.get("hid", trigger.get("button")))
    return dict(rule=index, enabled=rule["enabled"], peer_id=rule["peer_id"],
                trigger=fields, modifiers=trigger.get("modifiers", []),
                action_type=rule["action_type"], target=_target(rule["action_type"], rule["target"]))


def error_fields(exc):
    # str(exc), filenames, custom messages and traceback locals may contain credentials.
    fields = {"exception": type(exc).__name__}
    for name in ("errno", "winerror", "hresult"):
        number = getattr(exc, name, None)
        if type(number) is int:
            fields[name] = f"0x{number & 0xffffffff:08X}" if name == "hresult" else number
    if fields.get("errno") in errno.errorcode:
        fields["error_name"] = errno.errorcode[fields["errno"]]
    return fields


def app_version(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}(\.[0-9]{1,5}){2}", value) else None


class DiagnosticLog:
    def __init__(self):
        self._events = deque(maxlen=400)
        self._lock = threading.Lock()

    def record(self, event, **fields):
        # Callers supply only explicit scalar fields or fresh lists of modifier IDs/names.
        with self._lock:
            self._events.append(dict(time=_now(), event=event, **fields))

    def snapshot(self):
        with self._lock:
            return list(self._events)

    def hook(self, action, vk, scan, flags, down, hid):
        # Check both sides of the mapping. In particular VK_PACKET.scanCode is text.
        if vk not in WINDOWS_KEYS or (hid is not None and hid not in KEYS):
            return
        self.record("keyboard_hook", result=action, vk=vk, scan=scan, flags=flags,
                    injected=bool(flags & 0x12), extended=bool(flags & 1), down=bool(down), hid=hid)

    def report(self, engine):
        settings, backend = engine.settings, engine.backend
        peers = []
        for device_id, session in engine.sessions.copy().items():
            if not getattr(session, "connected", False):
                continue
            state = engine.state if session is engine.session else (
                "standby" if engine.participants.get(device_id) is session else "idle")
            peers.append(dict(device_id=device_id, name=session.peer_name,
                              version=app_version(getattr(session, "peer_version", None)),
                              control_state=state, available=engine.availability.get(device_id)))
        with settings.lock:
            rules = settings.get("remote_actions")
            master = settings.get("remote_actions_enabled")
        snapshot = dict(
            exported_at=_now(), version=__version__, platform=platform.system(),
            system_version=platform.platform(), architecture=platform.machine(),
            administrator=is_elevated() if sys.platform == "win32" else os.geteuid() == 0,
            device_id=engine.local_id, name=settings.get("name"), control_state=engine.state,
            peers=peers, remote_actions_enabled=master, rules=[_rule(i, r) for i, r in enumerate(rules, 1)],
            forward_injected=bool(backend.forward_injected),
            passthrough_hids=sorted(backend.passthrough_keys & KEYS),
            passthrough_buttons=sorted(backend.passthrough_buttons & BUTTONS),
            swap_ctrl_meta=bool(settings.get("swap_ctrl_meta", False)),
            paused=engine.paused, game_mode=engine.game, system_blocked=engine.system_blocked,
        )
        return json.dumps({"snapshot": snapshot, "events": self.snapshot()}, ensure_ascii=False, indent=2) + "\n"


diagnostics = DiagnosticLog()
