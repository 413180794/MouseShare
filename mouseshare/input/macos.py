"""Quartz event tap on its own run loop; tagged events avoid forwarding feedback."""
import threading

import ApplicationServices as AX
import Quartz as Q
from CoreFoundation import (
    CFMachPortCreateRunLoopSource,
    CFRunLoopAddSource,
    CFRunLoopGetCurrent,
    CFRunLoopRunInMode,
    kCFRunLoopCommonModes,
    kCFRunLoopDefaultMode,
)

from ..pointer_trace import trace
from ..i18n import exception_text, tr
from .base import MARKER, BaseBackend
from .keymap import HID_TO_MAC, MAC_CODES
from .mac_cursor import CursorShield

# IOKit IOLLEvent.h NX_DEVICE*KEYMASK bits distinguish the two sides in
# flagsChanged, even when releasing one Control while holding the other.
MODIFIER_FLAGS = {
    224: Q.kCGEventFlagMaskControl | 0x0001, 228: Q.kCGEventFlagMaskControl | 0x2000,
    225: Q.kCGEventFlagMaskShift | 0x0002, 229: Q.kCGEventFlagMaskShift | 0x0004,
    226: Q.kCGEventFlagMaskAlternate | 0x0020, 230: Q.kCGEventFlagMaskAlternate | 0x0040,
    227: Q.kCGEventFlagMaskCommand | 0x0008, 231: Q.kCGEventFlagMaskCommand | 0x0010,
}


class MacBackend(BaseBackend):
    local_keyboard_reclaims = False
    copy_modifier = {227, 231}
    def __init__(self, emit):
        super().__init__(emit)
        self.tap = None
        self.started = threading.Event()
        self.is_receiving = lambda: False
        self._capture_lock = threading.RLock()
        self._mouse_detached = False
        self._anchor = None
        self._cursor_shield = CursorShield()
        self.captured_moves = 0
        self.tap_interruptions = 0

    def reconcile_physical(self):
        # Only called while this computer owns its physical input. Never clear
        # a real held key/button or inspect the receiver's synthetic key state.
        with self._capture_lock:
            state = Q.kCGEventSourceStateHIDSystemState
            for key in tuple(self.keys):
                code = HID_TO_MAC.get(key)
                if code is not None and not Q.CGEventSourceKeyState(state, code):
                    self.recovered_releases += 1
                    self.physical(dict(type='key', key=key, down=False))
            for button in tuple(self.buttons):
                native = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}.get(button)
                if native is not None and not Q.CGEventSourceButtonState(state, native):
                    self.recovered_releases += 1
                    self.physical(dict(type='button', button=button, down=False, _synthetic=True))

    def cursor_hidden(self, hidden):
        trace.record('shield_request', hidden=hidden)
        self._cursor_shield.set_enabled(hidden)
        self.cursor_is_hidden = bool(hidden)

    def macro_modifiers_held(self):
        flags = Q.CGEventSourceFlagsState(Q.kCGEventSourceStateCombinedSessionState)
        return any(flags & mask for mask in MODIFIER_FLAGS.values())

    def focus_token(self):
        import AppKit
        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not app:
            return None
        pid = app.processIdentifier()
        windows = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly, Q.kCGNullWindowID) or []
        window = next((w.get(Q.kCGWindowNumber) for w in windows if w.get(Q.kCGWindowOwnerPID) == pid
                       and w.get(Q.kCGWindowLayer) == 0), None)
        return (pid, window) if window is not None else None

    def capture(self, enabled):
        trace.record('capture_request', enabled=enabled, previous=self.captured)
        # Consuming session events alone does not stop the hardware cursor.
        # Detach it while forwarding HID deltas, keeping the handoff position.
        with self._capture_lock:
            if enabled:
                if self.captured:
                    return
                # Retain cleanup responsibility even if the native call fails.
                self._mouse_detached = True
                try:
                    point = Q.CGEventGetLocation(Q.CGEventCreate(None))
                    self._anchor = (point.x, point.y)
                    self._cursor_shield.set_enabled(True)
                    result = Q.CGAssociateMouseAndMouseCursorPosition(False)
                    trace.record('associate', enabled=False, result=result)
                    if result != Q.kCGErrorSuccess:
                        raise OSError(tr('无法冻结 Mac 本机光标（{p0}）', p0=result))
                except Exception:
                    self.capture(False)
                    raise
                self.captured = True
            else:
                self.captured = False
                self._anchor = None
                self._cursor_shield.set_enabled(False)
                if self._mouse_detached:
                    try:
                        result = Q.CGAssociateMouseAndMouseCursorPosition(True)
                        trace.record('associate', enabled=True, result=result)
                    except Exception:
                        self.error = tr('恢复 Mac 本机光标失败，请重新检查权限或重启 MouseShare')
                        return
                    if result != Q.kCGErrorSuccess:
                        # Keep the flag set so stop/finally can retry restoration.
                        self.error = tr('无法恢复 Mac 本机光标（{p0}），请重新检查权限', p0=result)
                    else:
                        self._mouse_detached = False

    def stationary_event(self, event):
        """Let WindowServer apply a stationary move to our cursor surface.

        Returning NULL discards the position update as well. The forwarding
        path has already read the original hardware deltas; local recipients
        only see this fixed position with zero deltas on the shield window.
        """
        with self._capture_lock:
            if not self.captured or self._anchor is None:
                return event
            result = Q.CGWarpMouseCursorPosition(self._anchor)
            trace.record('warp', x=self._anchor[0], y=self._anchor[1], result=result)
            if result != Q.kCGErrorSuccess:
                raise OSError(tr('无法保持 Mac 光标位置（{p0}）', p0=result))
            Q.CGEventSetLocation(event, self._anchor)
            Q.CGEventSetIntegerValueField(event, Q.kCGMouseEventDeltaX, 0)
            Q.CGEventSetIntegerValueField(event, Q.kCGMouseEventDeltaY, 0)
            self.captured_moves += 1
            return event

    def permissions(self, request=False):
        if request:
            self.request_permission("accessibility")
            self.request_permission("input_monitoring")
        return all(self.permission_status().values())

    def permission_status(self):
        return {"accessibility": bool(AX.AXIsProcessTrusted()),
                "input_monitoring": bool(Q.CGPreflightListenEventAccess())}

    def request_permission(self, kind):
        if kind == "accessibility":
            AX.AXIsProcessTrustedWithOptions({AX.kAXTrustedCheckOptionPrompt: True})
        elif kind == "input_monitoring":
            Q.CGRequestListenEventAccess()
        else:
            raise ValueError("Unknown permission")

    def bounds(self):
        from ..displays import union
        return union(self.monitors())

    def monitors(self):
        return self.cached_monitors(self.read_monitors)

    def read_monitors(self):
        error, displays, count = Q.CGGetActiveDisplayList(16, None, None)
        if error or not displays:
            displays = [Q.CGMainDisplayID()]
        result = []
        for display in displays:
            rect = Q.CGDisplayBounds(display)
            result.append(dict(id=str(display), x=int(rect.origin.x), y=int(rect.origin.y),
                               w=int(rect.size.width), h=int(rect.size.height), primary=bool(Q.CGDisplayIsMain(display))))
        return result

    def desktop_active(self):
        session = Q.CGSessionCopyCurrentDictionary()
        return bool(session and not session.get("CGSSessionScreenIsLocked", False)
                    and session.get("kCGSessionOnConsoleKey", True))

    def start(self):
        if self.running:
            return
        self.error = ""
        if not self.permissions():
            self.error = tr('需要辅助功能和输入监控权限；授权后点击重新检查')
            return
        self.started.clear()
        threading.Thread(target=self.run, daemon=True, name="Quartz-input-tap").start()
        self.started.wait(3)

    def run(self):
        kinds = [Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged,
                 Q.kCGEventMouseMoved, Q.kCGEventLeftMouseDragged, Q.kCGEventRightMouseDragged,
                 Q.kCGEventOtherMouseDragged, Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp,
                 Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp,
                 Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventScrollWheel]
        mask = sum(1 << kind for kind in kinds)
        self._callback = self.callback
        self.tap = Q.CGEventTapCreate(Q.kCGHIDEventTap, Q.kCGHeadInsertEventTap,
                                     Q.kCGEventTapOptionDefault, mask, self._callback, None)
        if self.tap is None:
            self.error = tr('输入监听启动失败，请检查权限并重启 MouseShare')
            self.started.set()
            return
        source = CFMachPortCreateRunLoopSource(None, self.tap, 0)
        CFRunLoopAddSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
        Q.CGEventTapEnable(self.tap, True)
        self.running = True
        self.started.set()
        try:
            while self.running:
                CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.1, False)
        finally:
            self.capture(False)
            self.running = False
            Q.CGEventTapEnable(self.tap, False)

    def callback(self, proxy, kind, event, refcon):
        if kind in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
            self.tap_interruptions += 1
            self.capture(False)
            self.emit({"type": "command", "action": "panic"})
            Q.CGEventTapEnable(self.tap, True)
            return event
        if Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUserData) == MARKER:
            return event
        try:
            if kind in (Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged):
                # A text service may post a virtual paste chord. Leave its
                # events intact, even when our native file-paste shortcut is armed.
                if (self.is_receiving() and not self.captured
                        and Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUnixProcessID) > 0
                        and Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceStateID)
                        != Q.kCGEventSourceStateHIDSystemState):
                    trace.record('software_key_passthrough')
                    return event
                code = Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
                key = MAC_CODES.get(code)
                if key is None:
                    return None if self.captured else event
                if kind == Q.kCGEventFlagsChanged:
                    mask = {224: Q.kCGEventFlagMaskControl, 228: Q.kCGEventFlagMaskControl,
                            225: Q.kCGEventFlagMaskShift, 229: Q.kCGEventFlagMaskShift,
                            226: Q.kCGEventFlagMaskAlternate, 230: Q.kCGEventFlagMaskAlternate,
                            227: Q.kCGEventFlagMaskCommand, 231: Q.kCGEventFlagMaskCommand,
                            57: Q.kCGEventFlagMaskAlphaShift}.get(key, 0)
                    flags = Q.CGEventGetFlags(event)
                    down = bool(flags & mask)
                    if key in MODIFIER_FLAGS:
                        side = MODIFIER_FLAGS[key] & ~mask
                        opposite = MODIFIER_FLAGS[key ^ 4] & ~mask
                        if flags & (side | opposite):
                            down = bool(flags & side)
                        elif down:
                            down = key not in self.keys
                    # Caps Lock toggles a state; send a complete press on either transition.
                    if key == 57:
                        captured = self.physical({"type": "key", "key": key, "down": True})
                        self.physical({"type": "key", "key": key, "down": False})
                        return None if captured else event
                else:
                    down = kind == Q.kCGEventKeyDown
                message = {"type": "key", "key": key, "down": down}
            elif kind == Q.kCGEventScrollWheel:
                # Momentum may outlive the gesture that preceded a handoff.
                # Still forward it normally when this Mac is the source.
                message = {"type": "scroll",
                           "_momentum": bool(Q.CGEventGetIntegerValueField(event, Q.kCGScrollWheelEventMomentumPhase)),
                           "dx": Q.CGEventGetDoubleValueField(event, Q.kCGScrollWheelEventDeltaAxis2),
                           "dy": Q.CGEventGetDoubleValueField(event, Q.kCGScrollWheelEventDeltaAxis1)}
            elif kind in (Q.kCGEventMouseMoved, Q.kCGEventLeftMouseDragged,
                          Q.kCGEventRightMouseDragged, Q.kCGEventOtherMouseDragged):
                point = Q.CGEventGetLocation(event)
                message = {"type": "move", "x": point.x, "y": point.y,
                           "dx": Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaX),
                           "dy": Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaY)}
            else:
                native_button = Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventButtonNumber)
                button = {0: 1, 1: 2, 2: 3, 3: 4, 4: 5}.get(native_button)
                if button is None:
                    return event
                message = {"type": "button", "button": button,
                           "down": kind in (Q.kCGEventLeftMouseDown, Q.kCGEventRightMouseDown,
                                            Q.kCGEventOtherMouseDown)}
                if Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceStateID) != Q.kCGEventSourceStateHIDSystemState:
                    message["_synthetic"] = True
            with self._capture_lock:
                if message["type"] == "move" and self.captured:
                    self.stationary_event(event)
                if self.physical(message):
                    return event if message["type"] == "move" else None
                return event
        except Exception as exc:
            if isinstance(exc, OSError):
                self.error = exception_text(exc)
            self.capture(False)
            self.emit({"type": "command", "action": "panic"})
            return event

    def post(self, event):
        Q.CGEventSetIntegerValueField(event, Q.kCGEventSourceUserData, MARKER)
        Q.CGEventPost(Q.kCGHIDEventTap, event)

    def move(self, x, y):
        if self.injected_buttons:
            button = min(self.injected_buttons)
            kind = {1: Q.kCGEventLeftMouseDragged, 2: Q.kCGEventRightMouseDragged}.get(
                button, Q.kCGEventOtherMouseDragged)
            native = button - 1
        else:
            kind, native = Q.kCGEventMouseMoved, 0
        self.post(Q.CGEventCreateMouseEvent(None, kind, (x, y), native))
        trace.record('post_mouse', x=x, y=y, drag=bool(self.injected_buttons))

    def key(self, key, down):
        code = HID_TO_MAC.get(key)
        if code is None:
            return
        with self.inject_lock:
            repeat = down and key in self.injected_keys
            if repeat and key in MODIFIER_FLAGS:
                return  # Older senders may repeat a modifier while held.
            self.injected_keys.add(key) if down else self.injected_keys.discard(key)
            flags = 0
            for held in self.injected_keys:
                flags |= MODIFIER_FLAGS.get(held, 0)
            event = Q.CGEventCreateKeyboardEvent(None, code, down)
            Q.CGEventSetIntegerValueField(event, Q.kCGKeyboardEventAutorepeat, int(repeat))
            Q.CGEventSetFlags(event, flags)
            self.post(event)

    def button(self, button, down):
        point = Q.CGEventGetLocation(Q.CGEventCreate(None))
        self.button_at(button, down, (point.x, point.y))

    def button_at(self, button, down, position):
        # WindowServer can still report the position before the queued move.
        # A remote click belongs at the position from the same input stream.
        with self.inject_lock:
            x, y = position
            kind = {1: (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp),
                    2: (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp)}.get(
                        button, (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp))[0 if down else 1]
            event = Q.CGEventCreateMouseEvent(None, kind, position, button - 1)
            # Quartz clients use click-state to recognize double and triple clicks.
            import time
            now = time.monotonic()
            if down:
                last_time, last_button, last_point, count = getattr(self, "_click", (0, 0, (0, 0), 0))
                close = abs(x - last_point[0]) + abs(y - last_point[1]) < 8
                count = count + 1 if button == last_button and now - last_time < 0.45 and close else 1
                self._click = (now, button, position, count)
            count = getattr(self, "_click", (0, 0, (0, 0), 1))[3]
            Q.CGEventSetIntegerValueField(event, Q.kCGMouseEventClickState, count)
            self.post(event)
            if trace.path is not None:
                trace.record('post_button', x=x, y=y, down=down,
                             ctrl=bool(Q.CGEventGetFlags(event) & Q.kCGEventFlagMaskControl))
            self.injected_buttons.add(button) if down else self.injected_buttons.discard(button)

    def scroll(self, dx, dy):
        event = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 2, round(dy), round(dx))
        self.post(event)

