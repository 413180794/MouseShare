"""Receiver-owned bindings. No wire message supplies a target or arguments."""
import ctypes
import ipaddress
import logging
import os
import re
import struct
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from urllib.parse import urlparse

from .diagnostics import candidate, diagnostics, error_fields, trigger_fields
from .elevation import is_elevated
from .windows_shell import ShellError, initialize_com, open_on_desktop

MODIFIERS = ("ctrl", "alt", "shift", "meta")
MODIFIER_HIDS = dict(zip(range(224, 232), ("ctrl", "shift", "alt", "meta") * 2))
_INTERPRETERS = re.compile(
    r"(?:cmd|command|powershell(?:_ise)?|pwsh|wscript|cscript|mshta|rundll32|regsvr32|wsl|"
    r"(?:ba|da|z|c|k|tc)?sh|fish|env|osascript|pyw?|pythonw?[\d.]*|perl[\d.]*|ruby|node|php)(?:\.exe)?", re.I)
_SCRIPTS = {".bat", ".cmd", ".com", ".ps1", ".vbs", ".js", ".sh", ".py", ".pl", ".rb", ".desktop"}
_LOG = logging.getLogger(__name__)
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remote-action")
_SLOTS = threading.BoundedSemaphore(8)
_SAFE_LINK_FLAGS = (
    0x01 | 0x02 | 0x04 | 0x08 | 0x10 | 0x40 | 0x80
    | 0x40000 | 0x80000 | 0x100000 | 0x200000 | 0x400000 | 0x01000000
)


def _text(value):
    return isinstance(value, str) and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)


def _web_url(value):
    if (any(c.isspace() or c in '\\<>"\'|\x60^;$' for c in value)
            or "&&" in value or "&" in value.partition("#")[0].partition("?")[0]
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
    """Read only the local LinkInfo path (MS-SHLLINK 2.1–2.3), never invoke the shell."""
    with path.open("rb") as stream:
        data = stream.read(1_048_577)
    if (not 76 <= len(data) <= 1_048_576 or data[:4] != b"L\0\0\0"
            or data[4:20] != bytes.fromhex("0114020000000000c000000000000046")):
        return ""
    flags = int.from_bytes(data[20:24], "little")
    # Desktop links may carry relative paths, working directories, icons and
    # tracking metadata. Ignore them and use only the required local LinkInfo.
    if not flags & 2 or flags & ~_SAFE_LINK_FLAGS:
        return ""
    offset = 76
    if flags & 1:
        length = int.from_bytes(data[offset:offset + 2], "little")
        offset += 2 + length
        if length < 2 or data[offset - 2:offset] != b"\0\0":
            return ""
    if offset + 28 > len(data):
        return ""
    size, header, kind, volume, base, network, suffix = struct.unpack_from("<7I", data, offset)
    if (offset + size > len(data) or header not in (28, 36) or kind != 1 or network
            or not header <= volume <= base - 16 or not base < suffix < size):
        return ""
    info = data[offset:offset + size]
    volume_size, drive = struct.unpack_from("<II", info, volume)
    if not 16 <= volume_size <= base - volume or drive not in (2, 3, 5, 6):
        return ""
    try:
        if header == 36:
            wide_base, wide_suffix = struct.unpack_from("<II", info, 28)
            if not suffix < wide_base < wide_suffix < size:
                return ""
            # UTF-16 strings are not necessarily aligned in the file.
            parts = [info[wide_base:wide_suffix].decode("utf-16-le"),
                     info[wide_suffix:].decode("utf-16-le")]
        else:
            codec = "mbcs" if os.name == "nt" else "ascii"
            parts = [info[base:suffix].decode(codec), info[suffix:].decode(codec)]
        if any(not part.endswith("\0") or "\0" in part[:-1] for part in parts):
            return ""
        return "".join(part[:-1] for part in parts)
    except UnicodeError:
        return ""


def _program(value):
    path = Path(value)
    windows = sys.platform == "win32"
    if (not path.is_absolute() or value.startswith(("//", "\\"))
            or any(c in value for c in '"<>|;&`$') or ".." in path.parts
            or (windows and (":" in value[2:] or not _local_drive(path)))):
        return None
    resolved = path.resolve(strict=True)
    if (any(_INTERPRETERS.fullmatch(p.name) or p.suffix.lower() in _SCRIPTS
            for p in (path, resolved)) or path.suffix.lower() != resolved.suffix.lower()):
        return None
    suffix = path.suffix.lower()
    if windows:
        if not _local_drive(resolved) or not resolved.is_file():
            return None
        if suffix == ".lnk":
            target = _shortcut_target(resolved)
            if Path(target).suffix.lower() == ".exe":
                return resolve_target("launch_app", target)
            return None
        return str(resolved) if suffix == ".exe" else None
    if sys.platform == "darwin" and suffix == ".app":
        return str(resolved) if (resolved / "Contents/Info.plist").is_file() else None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    with resolved.open("rb") as stream:
        return str(resolved) if stream.read(2) != b"#!" else None


def resolve_target(action_type, target):
    """Return the exact executable, bundle or URL authorized for dispatch."""
    if not _text(target) or not target or target != target.strip():
        return None
    try:
        if action_type == "open_url" and _web_url(target):
            return target
        if action_type == "launch_app":
            return _program(target)
    except (ValueError, OSError, RuntimeError, OverflowError):
        pass
    return None


def valid_target(action_type, target):
    return resolve_target(action_type, target) is not None


def normalize_rule(rule):
    """Return a fresh canonical rule. Missing authorization fields fail closed."""
    if not isinstance(rule, dict):
        return None
    rid, peer, name = rule.get("id"), rule.get("peer_id"), rule.get("name", "")
    trigger = rule.get("trigger")
    if (not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid)
            or type(rule.get("enabled")) is not bool or not _text(name) or not _text(peer)
            or (peer != "*" and not re.fullmatch("[0-9a-f]{64}", peer))
            or not isinstance(trigger, dict)):
        return None
    if trigger.get("kind") == "key":
        code, mods = trigger.get("hid"), trigger.get("modifiers", [])
        if (type(code) is not int or not 4 <= code <= 231 or not isinstance(mods, list)
                or any(not isinstance(m, str) or m.lower() not in MODIFIERS for m in mods)):
            return None
        wanted = {m.lower() for m in mods}
        if MODIFIER_HIDS.get(code) in wanted:
            return None
        trigger = dict(kind="key", hid=code, modifiers=[m for m in MODIFIERS if m in wanted])
    elif trigger.get("kind") == "button":
        code = trigger.get("button")
        if type(code) is not int or code not in (3, 4, 5) or trigger.get("modifiers", []) != []:
            return None
        trigger = dict(kind="button", button=code)
    else:
        return None
    action = rule.get("action_type")
    # Store the reviewed executable itself. Retargeting a shortcut cannot change authorization.
    target = resolve_target(action, rule.get("target"))
    if target is None:
        return None
    return dict(id=rid, enabled=rule["enabled"], name=name.strip(), peer_id=peer,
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


def _windows_open_url(target):
    with ExitStack() as stack:
        try:
            initialize_com(stack)
        except Exception:
            # Even if COM is unavailable or the worker already uses a different
            # apartment, still attempt ShellExecuteW through Python's startfile.
            _LOG.warning("COM unavailable for direct URL launch")
        os.startfile(target)


def _record_action(rule, result, **fields):
    trigger = rule["trigger"]
    kind = trigger["kind"]
    code = trigger.get("hid", trigger.get("button"))
    if candidate(kind, code):
        diagnostics.record("action", result=result, action_type=rule["action_type"],
                           source=rule["peer_id"], **trigger_fields(kind, code), **fields)


def _try_desktop(rule, target, current):
    try:
        if not is_elevated():
            return False
        if open_on_desktop(target, current):
            return True
    except Exception as exc:
        _record_action(rule, "desktop_failed", method="IShellDispatch2",
                       stage=exc.stage if isinstance(exc, ShellError) else "desktop", **error_fields(exc))
        _LOG.warning("Desktop launch unavailable (%s)", type(exc).__name__)
    return False


def _launch(action, target):
    windows = sys.platform == "win32"
    if windows and action == "open_url":
        _windows_open_url(target)
        return
    path = PureWindowsPath(target) if windows else Path(target)
    if action == "open_url":
        argv = ["open" if sys.platform == "darwin" else "xdg-open", target]
        cwd = str(Path.home())
    else:
        if windows and (not path.is_absolute() or path.suffix.lower() != ".exe"):
            raise ValueError("Expected a resolved executable")
        bundle = sys.platform == "darwin" and path.suffix.lower() == ".app"
        argv = ["open", "-a", str(path)] if bundle else [target]
        cwd = str(path.parent)
    options = {}
    if not windows:
        options["start_new_session"] = True
        if sys.platform.startswith("linux") and getattr(sys, "frozen", False):
            env = os.environ.copy()
            original = env.pop("LD_LIBRARY_PATH_ORIG", None)
            if original:
                env["LD_LIBRARY_PATH"] = original
            else:
                env.pop("LD_LIBRARY_PATH", None)
            options["env"] = env
    child = subprocess.Popen(argv, shell=False, close_fds=True, cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    if not windows:
        threading.Thread(target=child.wait, daemon=True, name="remote-action-wait").start()


def execute(rule, current):
    action, target = rule["action_type"], rule["target"]
    result = "cancelled"
    method, failure = None, {}
    try:
        authorized = current()
        _record_action(rule, "recheck", authorized=authorized)
        if authorized:
            resolved = resolve_target(action, target)
            if resolved is None:
                result = "invalid"
            elif current():  # Filesystem validation can outlive an entire control round.
                if sys.platform == "win32" and _try_desktop(rule, resolved, current):
                    method = "IShellDispatch2"
                    result = "submitted"
                elif current():  # Keep the same authorization gate on direct fallback.
                    method = "Popen"
                    if action == "open_url":
                        method = {"win32": "ShellExecuteW", "darwin": "open"}.get(sys.platform, "xdg-open")
                    elif sys.platform == "darwin" and resolved.lower().endswith(".app"):
                        method = "open"
                    _launch(action, resolved)
                    result = "submitted"
    except Exception as exc:
        failure = error_fields(exc)
        result = type(exc).__name__  # Exception messages can contain the complete URL/path.
    _record_action(rule, result, method=method, **failure)
    level = logging.INFO if result in ("submitted", "cancelled") else logging.WARNING
    _LOG.log(level, "remote action id=%s type=%s result=%s", rule["id"], action, result)


def submit(rule, current):
    if not _SLOTS.acquire(blocking=False):
        _record_action(rule, "busy")
        _LOG.warning("remote action id=%s type=%s result=busy", rule["id"], rule["action_type"])
        return
    try:
        future = _POOL.submit(execute, rule, current)
    except RuntimeError:
        _SLOTS.release()
        _record_action(rule, "unavailable")
        _LOG.warning("remote action id=%s type=%s result=unavailable", rule["id"], rule["action_type"])
        return
    future.add_done_callback(lambda _: _SLOTS.release())


class RemoteActions:
    """Only the input owner mutates key state. A press keeps its initial disposition."""

    def __init__(self, clock):
        self.clock = clock
        self.last_run = {}
        self.reset()

    def reset(self, rules=(), modifiers=(), *, enabled=True):
        self.enabled = enabled
        self.rules = rules
        self.remote_pressed_hids = set(modifiers)
        self.remote_pressed_buttons = set()
        self.swallowed_keys = set()
        self.swallowed_buttons = set()
        self.released_modifiers = set()

    def intercept(self, kind, code, down, peer, current, release_modifiers):
        keyboard = kind == "key"
        swallowed = self.swallowed_keys if keyboard else self.swallowed_buttons
        held = self.remote_pressed_hids if keyboard else self.remote_pressed_buttons
        trace = candidate(kind, code)
        # Evaluate against the other keys before adding the new press. RAlt is itself a trigger.
        modifiers = {MODIFIER_HIDS[k] for k in self.remote_pressed_hids
                     if k in MODIFIER_HIDS and k not in self.swallowed_keys and (not keyboard or k != code)}
        if trace:
            fields = dict(peer_id=peer, master_enabled=self.enabled, active_modifiers=sorted(modifiers),
                          **trigger_fields(kind, code))
            diagnostics.record("receive", down=down, repeat=down and code in held, **fields)
        if not down:
            held.discard(code)
            if keyboard and code in self.released_modifiers:
                self.released_modifiers.remove(code)
                return True
            if code in swallowed:
                swallowed.remove(code)
                return True
            return False
        if code in swallowed or (keyboard and code in self.released_modifiers):
            return True
        if code in held:
            return False
        held.add(code)
        if not self.enabled or not self.rules:
            if trace:
                diagnostics.record("decision", result="no_rules" if self.enabled else "master_disabled", **fields)
            return False
        # A device-specific binding takes precedence over a shared default.
        for source in (peer, "*"):
            for index, rule in enumerate(self.rules, 1):
                trigger = rule["trigger"]
                if (rule["peer_id"] == "*") != (source == "*"):
                    continue
                if not rule["enabled"]:
                    reason = "skipped_rule_disabled"
                elif rule["peer_id"] != source:
                    reason = "skipped_peer_mismatch"
                elif trigger["kind"] != kind or trigger.get("hid" if keyboard else "button") != code:
                    reason = "skipped_trigger_mismatch"
                elif modifiers != set(trigger.get("modifiers", [])):
                    reason = "skipped_modifier_mismatch"
                else:
                    reason = None
                if reason:
                    if trace:
                        diagnostics.record("decision", rule=index, result=reason, **fields)
                    continue
                if not current():
                    if trace:
                        diagnostics.record("decision", rule=index, result="authorization_expired", **fields)
                    return False
                swallowed.add(code)
                if modifiers:
                    # Release on the input owner before a new window can take focus.
                    try:
                        self.released_modifiers.update(release_modifiers())
                    except Exception as exc:
                        if trace:
                            diagnostics.record("release_failed", rule=index, **fields, **error_fields(exc))
                        raise
                now, rid = self.clock(), rule["id"]
                if now - self.last_run.get(rid, -1) >= 0.5:
                    self.last_run[rid] = now
                    if trace:
                        diagnostics.record("decision", rule=index, result="matched", **fields)
                    submit(rule, current)
                elif trace:
                    diagnostics.record("decision", rule=index, result="cooldown_suppressed", **fields)
                return True
        if trace:
            diagnostics.record("decision", result="no_match", **fields)
        return False
