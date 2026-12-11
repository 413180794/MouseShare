"""Common native callback handling. Callbacks never perform network or disk I/O."""
import threading
import time

from ..i18n import tr
from .keymap import parse_passthrough_triggers

MARKER = 0x4D534852
CTRL = {224, 228}
SHIFT = {225, 229}
ALT = {226, 230}
META = {227, 231}
MODIFIER_FAMILIES = (CTRL, SHIFT, ALT, META)
MODIFIER_FAMILY = {code: frozenset(group) for group in MODIFIER_FAMILIES for code in group}
MODIFIERS = frozenset(range(224, 232))
RESTORE_GRACE_SECONDS = 0.5


class BaseBackend:
    local_keyboard_reclaims = True
    shortcuts = {41: "panic", 69: "game", 6: "share_copy", 25: "share_paste", 44: "switch_peer"}
    shortcut_modifiers = (CTRL, ALT)
    copy_modifier = CTRL
    def __init__(self, emit):
        self.emit = emit
        self.captured = False
        self.running = False
        self.error = ""
        self.keys = set()
        self.buttons = set()
        self.forwarded_keys = set()
        self.forwarded_buttons = set()
        self.forward_injected = False
        self.macro_diagnostics = False
        self.passthrough_buttons = frozenset()
        self.passthrough_keys = frozenset()
        self.active_passthrough_buttons = set()
        self.active_passthrough_keys = set()
        self.passthrough_suppressed_keys = {}
        self.injected_keys = set()
        self.injected_buttons = set()
        self.inject_lock = threading.RLock()
        self.hotkey_keys = set()
        self.last_local = time.monotonic()
        self.native_file_paste_ready = False
        self.sharing_shortcuts_enabled = False
        self.switch_shortcut_enabled = False
        self.cursor_is_hidden = False
        self.recovered_releases = 0
        self._monitors, self.monitor_checked = [], 0

    def physical(self, event):
        self.last_local = time.monotonic()
        if event["type"] == "key":
            key, down = event["key"], event["down"]
            if self.captured and 224 <= key <= 231 and down and key in self.keys:
                return True  # A held modifier has no typematic transitions to forward.
            if down:
                self.keys.add(key)
            else:
                self.keys.discard(key)
            if key in self.hotkey_keys:
                if not down:
                    self.hotkey_keys.discard(key)
                return True
            modifiers = (CTRL, ALT) if key in {6, 25, 44} else self.shortcut_modifiers
            action = self.shortcuts.get(key) if all(self.keys & group for group in modifiers) else None
            if (key in {6, 25, 44} and self.copy_modifier == CTRL and 230 in self.keys and 226 not in self.keys):
                action = None  # AltGr must continue producing layout-specific characters.
            if action in {'share_copy', 'share_paste'} and not self.sharing_shortcuts_enabled:
                action = None
            if action == 'switch_peer' and not self.switch_shortcut_enabled:
                action = None
            if (down and key == 25 and self.native_file_paste_ready and self.keys & self.copy_modifier
                    and not self.keys & (ALT | {225, 229})):
                action = 'share_paste'
            if down and action:
                self.hotkey_keys.add(key)
                if action in {'panic', 'game'}:
                    self.capture(False)
                self.emit({"type": "command", "action": action})
                return True
        elif event["type"] == "button":
            if event["down"]:
                self.buttons.add(event["button"])
            else:
                self.buttons.discard(event["button"])
        captured = self.captured
        accepted = self.emit(event)
        if accepted is False:
            self.capture(False)
        return captured and accepted is not False

    def configure(self, *, forward_injected=False, passthrough_triggers=(), macro_diagnostics=False):
        buttons, keys, _, _ = parse_passthrough_triggers(passthrough_triggers)
        self.forward_injected = bool(forward_injected)
        self.macro_diagnostics = bool(macro_diagnostics)
        self.passthrough_buttons = buttons
        self.passthrough_keys = keys

    def should_passthrough(self, event):
        if not self.captured:
            return False
        kind = event["type"]
        down = bool(event.get("down", True))
        if kind == "button":
            button = event["button"]
            if not down:
                if button in self.active_passthrough_buttons:
                    return True
                if not self.forward_injected or button in self.buttons:
                    return False
                return button in self.passthrough_buttons
            if not self.forward_injected:
                return False
            if button in self.active_passthrough_buttons:
                return True
            return button in self.passthrough_buttons and button not in self.buttons
        if kind == "key":
            key = event["key"]
            if not down:
                if key in self.active_passthrough_keys:
                    return True
                if not self.forward_injected or key in self.keys or key in self.hotkey_keys:
                    return False
                return key in self.passthrough_keys
            if not self.forward_injected:
                return False
            if key in self.active_passthrough_keys:
                return True
            if key not in self.passthrough_keys or key in self.hotkey_keys or key in self.keys:
                return False
            if self.keys & CTRL and self.keys & ALT:
                return False
            return True
        return False

    def passthrough(self, event):
        if not self.should_passthrough(event):
            return False
        kind = event["type"]
        down = bool(event.get("down", True))
        if kind == "button":
            button = event["button"]
            if down:
                self.active_passthrough_buttons.add(button)
            else:
                self.active_passthrough_buttons.discard(button)
        elif kind == "key":
            key = event["key"]
            family = MODIFIER_FAMILY.get(key)
            if down:
                self.active_passthrough_keys.add(key)
                if family:
                    for code in list(self.passthrough_suppressed_keys):
                        if code in family and self.passthrough_suppressed_keys[code]["released_at"] is not None:
                            self.passthrough_suppressed_keys.pop(code, None)
            else:
                self.active_passthrough_keys.discard(key)
                if family:
                    now = time.monotonic()
                    for code in list(self.passthrough_suppressed_keys):
                        if code in family:
                            if self.passthrough_suppressed_keys[code]["payload_seen"]:
                                self.passthrough_suppressed_keys[code]["released_at"] = now
                            else:
                                self.passthrough_suppressed_keys.pop(code, None)
                    for mod in list(self.forwarded_keys & family):
                        self.forwarded_injected({"type": "key", "key": mod, "down": False})
        return True

    def passthrough_injected(self, event, *, extra_active_keys=()):
        """Pass macro-synthesized release/restore of a physically held passthrough modifier locally."""
        if not (self.captured and self.forward_injected) or event["type"] != "key":
            return False
        key, down = event["key"], bool(event["down"])
        family = MODIFIER_FAMILY.get(key)
        if family is None:
            return False
        active_set = self.active_passthrough_keys | set(extra_active_keys)
        family_active = bool(family & active_set)
        if not down:
            if family_active and key not in self.forwarded_keys:
                self.passthrough_suppressed_keys[key] = {"payload_seen": False, "released_at": None}
                return True
            return False
        now = time.monotonic()
        match_key = key if key in self.passthrough_suppressed_keys else None
        if match_key is None:
            match_key = next(
                (
                    code for code in family
                    if code in self.passthrough_suppressed_keys
                    and self.passthrough_suppressed_keys[code]["payload_seen"]
                ),
                None,
            )
        if match_key is None:
            return False
        entry = self.passthrough_suppressed_keys[match_key]
        released_at = entry["released_at"]
        in_grace = released_at is not None and (now - released_at) <= RESTORE_GRACE_SECONDS
        if not family_active and not in_grace:
            self.passthrough_suppressed_keys.pop(match_key, None)
            return False
        self.passthrough_suppressed_keys.pop(match_key, None)
        return bool(entry["payload_seen"])

    def forwarded_injected(self, event):
        if not (self.captured and self.forward_injected):
            return False
        if event["type"] == "key":
            key, down = event["key"], event["down"]
            if 224 <= key <= 231 and down and key in self.forwarded_keys:
                return True
            if down:
                self.forwarded_keys.add(key)
            else:
                self.forwarded_keys.discard(key)
            if key not in MODIFIERS:
                for entry in self.passthrough_suppressed_keys.values():
                    entry["payload_seen"] = True
        elif event["type"] == "button":
            if event["down"]:
                self.forwarded_buttons.add(event["button"])
            else:
                self.forwarded_buttons.discard(event["button"])
            for entry in self.passthrough_suppressed_keys.values():
                entry["payload_seen"] = True
        accepted = self.emit({**event, "_injected": True})
        if accepted is False:
            self.capture(False)
            return False
        return True

    def capture(self, enabled):
        self.captured = enabled
        if not enabled:
            self.forwarded_keys.clear()
            self.forwarded_buttons.clear()
            self.active_passthrough_keys.clear()
            self.active_passthrough_buttons.clear()
            self.passthrough_suppressed_keys.clear()

    def cursor_hidden(self, hidden):
        self.cursor_is_hidden = bool(hidden)

    def button_at(self, button, down, position):
        self.button(button, down)

    def focus_token(self):
        return None

    def reconcile_physical(self):
        """Platforms may recover releases missed while native monitoring was interrupted."""
        return None

    def lock_states(self):
        """Return toggle-key states (e.g. num/caps/scroll) when supported by the platform."""
        return {}

    def sync_locks(self, states):
        """Align local toggle-key states with the remote controller on entry."""
        return None

    def active_modifiers(self):
        """Return currently held physical modifier HID codes (224..231)."""
        return sorted(key for key in self.keys if key in MODIFIERS)

    def sync_modifiers(self, modifiers):
        """Reset any lingering injected keys and align receiver modifiers on entry."""
        desired = [code for code in (modifiers or ()) if code in MODIFIERS]
        with self.inject_lock:
            self.release_all()
            for code in desired:
                self.key(code, True)

    def is_elevated(self):
        """Return True when this backend runs with elevated OS privileges."""
        return False

    def foreground_elevated(self):
        """Return (elevated, exe_name) when foreground window outranks this process."""
        return False, ""

    def clipboard_shortcut(self, action):
        # A clipboard callback runs on the GUI thread while the input owner can
        # release remote keys. Keep the entire synthetic chord atomic with both.
        with self.inject_lock:
            self.release_all()
            for modifier in range(224, 232):
                self.key(modifier, False)
            modifier = min(self.copy_modifier)
            key = 6 if action == 'copy' else 25
            try:
                self.key(modifier, True)
                self.key(key, True)
                self.key(key, False)
            finally:
                self.key(modifier, False)

    def ready(self):
        return self.running and not self.error

    def permissions(self, request=False):
        return True

    def permission_status(self):
        return {}

    def bounds(self):
        return (0, 0, 1920, 1080)

    def monitors(self):
        x, y, w, h = self.bounds()
        return [dict(id='primary', x=int(x), y=int(y), w=int(w), h=int(h), primary=True)]

    def cached_monitors(self, read):
        now = time.monotonic()
        if not self._monitors or now-self.monitor_checked >= 1:
            self._monitors = read()
            self.monitor_checked = now
        return self._monitors

    def screen_info(self):
        from ..displays import union
        monitors = self.monitors()
        x, y, w, h = union(monitors)
        return dict(x=int(x), y=int(y), w=int(w), h=int(h), monitors=monitors)

    def monitor_at(self, point):
        from ..displays import project
        screen = self.screen_info()
        x, y = project(point, screen)
        monitor = next(m for m in screen['monitors'] if m['x'] <= x < m['x']+m['w']
                       and m['y'] <= y < m['y']+m['h'])
        return tuple(monitor[k] for k in ('x', 'y', 'w', 'h'))

    def foreground(self):
        return "", False

    def desktop_active(self):
        return True

    def release_all(self):
        with self.inject_lock:
            for key in list(self.injected_keys):
                self.key(key, False)
            for button in list(self.injected_buttons):
                self.button(button, False)
            self.injected_keys.clear()
            self.injected_buttons.clear()

    def stop(self):
        self.capture(False)
        self.release_all()
        self.running = False


class NullBackend(BaseBackend):
    """Headless test backend for state-machine tests and unsupported platforms."""
    def start(self):
        self.error = tr('当前平台缺少原生键鼠输入服务')

    def move(self, x, y):
        pass

    def key(self, key, down):
        self.injected_keys.add(key) if down else self.injected_keys.discard(key)

    def button(self, button, down):
        self.injected_buttons.add(button) if down else self.injected_buttons.discard(button)

    def scroll(self, dx, dy):
        pass

