"""Receiver-owned bindings. No wire message supplies a target or arguments."""
import ctypes
import ipaddress
import logging
import os
import re
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

MODIFIERS = ("ctrl", "alt", "shift", "meta")
MODIFIER_HIDS = dict(zip(range(224, 232), ("ctrl", "shift", "alt", "meta") * 2))
_INTERPRETERS = re.compile(
    r"(?:cmd|command|powershell(?:_ise)?|pwsh|wscript|cscript|mshta|rundll32|regsvr32|wsl|"
    r"(?:ba|da|z|c|k|tc)?sh|fish|env|osascript|pythonw?[\d.]*|perl|ruby|node|php)(?:\.exe)?", re.I)
_SCRIPTS = {".bat", ".cmd", ".com", ".ps1", ".vbs", ".js", ".sh", ".py", ".pl", ".rb", ".desktop"}
_LOG = logging.getLogger(__name__)
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remote-action")
_SLOTS = threading.BoundedSemaphore(8)


def _text(value):
    return isinstance(value, str) and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)


def _web_url(value):
    if (any(c.isspace() or c in '\\<>"\'|\x60^;$' for c in value)
            or "&&" in value or "&" in value.partition("?")[0]
            or re.search(r"%(?:[01][0-9a-f]|7f|(?![0-9a-f]{2}))", value, re.I)):
        return False
    url = urlparse(value)
    host = url.hostname
    if (url.scheme not in ("http", "https") or not url.netloc or not host
            or url.username is not None or url.port == 0 or url.netloc.endswith(":")):
        return False
    if ":" in host:
        ipaddress.IPv6Address(host)
        return url.netloc.startswith("[") and url.netloc.partition("]")[2] in ("", f":{url.port}")
    ascii_host = host.removesuffix(".").encode("idna").decode("ascii")
    return len(ascii_host) <= 253 and all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", part)
        for part in ascii_host.split("."))


def _local_drive(path):
    return (bool(re.fullmatch("[A-Za-z]:", path.drive))
            and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 5, 6))


def _shortcut_target(path):
    from PySide6.QtCore import QFileInfo

    # MS-SHLLINK 2.1: LinkFlags follows the header size and CLSID. Reject
    # saved arguments, alternate credentials and expandable targets.
    with path.open("rb") as stream:
        header = stream.read(76)
    if (len(header) != 76 or int.from_bytes(header[:4], "little") != 76
            or int.from_bytes(header[20:24], "little") & (0x20 | 0x200 | 0x2000)):
        return ""
    return QFileInfo(str(path)).symLinkTarget()


def _program(value):
    path = Path(value)
    windows = sys.platform == "win32"
    if (not path.is_absolute() or value.startswith(("//", "\\"))
            or any(c in value for c in '"<>|;&\x60$') or ".." in path.parts
            or (windows and (":" in value[2:] or not _local_drive(path)))):
        return False
    resolved = path.resolve(strict=True)
    if (any(_INTERPRETERS.fullmatch(p.name) or p.suffix.lower() in _SCRIPTS
            for p in (path, resolved)) or path.suffix.lower() != resolved.suffix.lower()):
        return False
    suffix = path.suffix.lower()
    if windows:
        if not _local_drive(resolved) or not path.is_file():
            return False
        if suffix == ".lnk":
            target = _shortcut_target(path)
            return Path(target).suffix.lower() == ".exe" and valid_target("launch_app", target)
        return suffix == ".exe"
    if sys.platform == "darwin" and suffix == ".app":
        return path.is_dir() and (path / "Contents/Info.plist").is_file()
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    with path.open("rb") as stream:
        return stream.read(2) != b"#!"


def valid_target(action_type, target):
    if not _text(target) or not target or target != target.strip():
        return False
    try:
        if action_type == "open_url":
            return _web_url(target)
        return action_type == "launch_app" and _program(target)
    except (ValueError, OSError, RuntimeError, OverflowError):
        return False


def normalize_rule(rule):
    """Return a fresh canonical rule. Missing authorization fields fail closed."""
    if not isinstance(rule, dict):
        return None
    rid, peer, name = rule.get("id"), rule.get("peer_id"), rule.get("name", "")
    trigger = rule.get("trigger")
    if (not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid)
            or type(rule.get("enabled")) is not bool or not _text(name) or not _text(peer)
            or not isinstance(trigger, dict)):
        return None
    if trigger.get("kind") == "key":
        code, mods = trigger.get("hid"), trigger.get("modifiers", [])
        if (type(code) is not int or not 4 <= code <= 231 or not isinstance(mods, list)
                or any(not isinstance(m, str) or m.lower() not in MODIFIERS for m in mods)):
            return None
        wanted = {m.lower() for m in mods}
        trigger = dict(kind="key", hid=code, modifiers=[m for m in MODIFIERS if m in wanted])
    elif trigger.get("kind") == "button":
        code = trigger.get("button")
        if type(code) is not int or code not in (3, 4, 5) or trigger.get("modifiers", []) != []:
            return None
        trigger = dict(kind="button", button=code)
    else:
        return None
    action, target = rule.get("action_type"), rule.get("target")
    if not valid_target(action, target):
        return None
    return dict(id=rid, enabled=rule["enabled"], name=name.strip(), peer_id=peer or "*",
                trigger=trigger, action_type=action, target=target)


def normalize_rules(values, *, strict=False):
    result, seen = [], set()
    if not isinstance(values, list):
        if strict:
            raise ValueError("Expected a list of remote actions")
        return []
    for raw in values:
        rule = normalize_rule(raw)
        if rule is None or rule["id"] in seen:
            if strict:
                raise ValueError("Invalid or duplicate remote action")
            continue
        seen.add(rule["id"])
        result.append(rule)
    return result


def _launch(action, target):
    if sys.platform == "win32":
        if action == "open_url":
            os.startfile(target)
            return
        if target.lower().endswith(".lnk"):
            execute = ctypes.windll.shell32.ShellExecuteW
            execute.restype = ctypes.c_void_p
            execute.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
            if (execute(None, "open", target, None, None, 1) or 0) <= 32:
                raise OSError("ShellExecuteW failed")
            return
    if action == "open_url":
        argv = ["open" if sys.platform == "darwin" else "xdg-open", target]
    elif sys.platform == "darwin" and target.lower().endswith(".app"):
        argv = ["open", "-a", target]
    else:
        argv = [target]
    subprocess.Popen(argv, shell=False, close_fds=True)


def execute(rule, current):
    action, target = rule["action_type"], rule["target"]
    result = "cancelled"
    try:
        if current():
            if not valid_target(action, target):
                result = "invalid"
            elif current():  # Filesystem validation can outlive an entire control round.
                _launch(action, target)
                result = "submitted"
    except Exception as exc:
        result = type(exc).__name__  # Exception messages can contain the complete URL/path.
    level = logging.INFO if result in ("submitted", "cancelled") else logging.WARNING
    _LOG.log(level, "remote action id=%s type=%s result=%s", rule["id"], action, result)


def submit(rule, current):
    if not _SLOTS.acquire(blocking=False):
        _LOG.warning("remote action id=%s type=%s result=busy", rule["id"], rule["action_type"])
        return
    try:
        future = _POOL.submit(execute, rule, current)
    except RuntimeError:
        _SLOTS.release()
        _LOG.warning("remote action id=%s type=%s result=unavailable", rule["id"], rule["action_type"])
        return
    future.add_done_callback(lambda _: _SLOTS.release())


class RemoteActions:
    """Only the input owner mutates key state. A press keeps its initial disposition."""

    def __init__(self, clock):
        self.clock = clock
        self.last_run = {}
        self.reset()

    def reset(self, rules=(), modifiers=()):
        self.rules = rules
        self.remote_pressed_hids = set(modifiers)
        self.remote_pressed_buttons = set()
        self.swallowed_keys = set()
        self.swallowed_buttons = set()

    def intercept(self, kind, code, down, peer, current):
        keyboard = kind == "key"
        swallowed = self.swallowed_keys if keyboard else self.swallowed_buttons
        held = self.remote_pressed_hids if keyboard else self.remote_pressed_buttons
        if not down:
            held.discard(code)
            if code in swallowed:
                swallowed.remove(code)
                return True
            return False
        if code in swallowed:
            return True
        if code in held:
            return False
        held.add(code)
        if not self.rules:
            return False
        modifiers = {MODIFIER_HIDS[k] for k in self.remote_pressed_hids
                     if k in MODIFIER_HIDS and (not keyboard or k != code)}
        # A device-specific binding takes precedence over a shared default.
        for source in (peer, "*"):
            for rule in self.rules:
                trigger = rule["trigger"]
                if (not rule["enabled"] or rule["peer_id"] != source or trigger["kind"] != kind
                        or trigger.get("hid" if keyboard else "button") != code
                        or modifiers != set(trigger.get("modifiers", []))):
                    continue
                if not current():
                    return False
                swallowed.add(code)
                now, rid = self.clock(), rule["id"]
                if now - self.last_run.get(rid, -1) >= 0.5:
                    self.last_run[rid] = now
                    submit(rule, current)
                return True
        return False
