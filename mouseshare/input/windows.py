"""Windows hooks on a dedicated message-loop thread; SendInput for tagged injection."""
import ctypes as C
import threading
from ctypes import wintypes as W

from ..diagnostics import KEYS, WINDOWS_KEYS, diagnostics
from ..elevation import is_elevated as _is_process_elevated, is_pid_elevated
from ..i18n import tr
from ..macro_log import macro_log
from .base import ALT, CTRL, MARKER, META, MODIFIER_FAMILY, MODIFIERS, BaseBackend
from .keymap import (
    HID_TO_WIN,
    MENU_MASK_VKS,
    WIN_VK_DIRECT,
    WIN_VK_ZERO_SCAN_NAV,
    decode_windows_key,
    is_altgr_fake_ctrl,
    packet_hook_action,
    unicode_key_inputs,
)
from .windows_cursor import WindowsCursorShield

U = C.WinDLL("user32", use_last_error=True)
K = C.WinDLL("kernel32", use_last_error=True)
ULONG_PTR = C.c_size_t
LRESULT = C.c_ssize_t
HOOKPROC = C.WINFUNCTYPE(LRESULT, C.c_int, W.WPARAM, W.LPARAM)
WNDPROC = C.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)


class WindowClass(C.Structure):
    _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", C.c_int),
                ("cbWndExtra", C.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HANDLE),
                ("hCursor", W.HANDLE), ("hbrBackground", W.HANDLE),
                ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]


class RawInputDevice(C.Structure):
    _fields_ = [("usUsagePage", W.USHORT), ("usUsage", W.USHORT),
                ("dwFlags", W.DWORD), ("hwndTarget", W.HWND)]


class RawInputHeader(C.Structure):
    _fields_ = [("dwType", W.DWORD), ("dwSize", W.DWORD),
                ("hDevice", W.HANDLE), ("wParam", W.WPARAM)]


class RawMouse(C.Structure):
    # ulButtons represents the aligned button union in RAWMOUSE.
    _fields_ = [("usFlags", W.USHORT), ("ulButtons", W.ULONG), ("ulRawButtons", W.ULONG),
                ("lLastX", W.LONG), ("lLastY", W.LONG), ("ulExtraInformation", W.ULONG)]


class RawMouseInput(C.Structure):
    _fields_ = [("header", RawInputHeader), ("mouse", RawMouse)]


class MouseHook(C.Structure):
    _fields_ = [("pt", W.POINT), ("mouseData", W.DWORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KeyHook(C.Structure):
    _fields_ = [("vkCode", W.DWORD), ("scanCode", W.DWORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]


class MouseInput(C.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD),
                ("dwFlags", W.DWORD), ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KeyInput(C.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HardwareInput(C.Structure):
    _fields_ = [("uMsg", W.DWORD), ("wParamL", W.WORD), ("wParamH", W.WORD)]


class InputUnion(C.Union):
    _fields_ = [("mi", MouseInput), ("ki", KeyInput), ("hi", HardwareInput)]


class Input(C.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", W.DWORD), ("data", InputUnion)]


# Explicit pointer-sized signatures are required on Windows x64.
U.SetWindowsHookExW.argtypes = [C.c_int, HOOKPROC, W.HINSTANCE, W.DWORD]
U.SetWindowsHookExW.restype = W.HANDLE
U.CallNextHookEx.argtypes = [W.HANDLE, C.c_int, W.WPARAM, W.LPARAM]
U.CallNextHookEx.restype = LRESULT
U.UnhookWindowsHookEx.argtypes = [W.HANDLE]
U.SendInput.argtypes = [W.UINT, C.POINTER(Input), C.c_int]
U.SendInput.restype = W.UINT
U.GetForegroundWindow.restype = W.HWND
U.GetCursorPos.argtypes = [C.POINTER(W.POINT)]
U.GetCursorPos.restype = W.BOOL
U.GetWindowRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
U.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
U.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
U.GetWindowThreadProcessId.restype = W.DWORD
U.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
U.MonitorFromWindow.restype = W.HANDLE
U.GetMonitorInfoW.argtypes = [W.HANDLE, C.c_void_p]
U.PostThreadMessageW.argtypes = [W.DWORD, W.UINT, W.WPARAM, W.LPARAM]
U.OpenInputDesktop.argtypes = [W.DWORD, W.BOOL, W.DWORD]
U.OpenInputDesktop.restype = W.HANDLE
U.GetUserObjectInformationW.argtypes = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)]
U.CloseDesktop.argtypes = [W.HANDLE]
U.RegisterClassW.argtypes = [C.POINTER(WindowClass)]
U.RegisterClassW.restype = W.WORD
U.UnregisterClassW.argtypes = [W.LPCWSTR, W.HINSTANCE]
U.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                            C.c_int, C.c_int, C.c_int, C.c_int,
                            W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p]
U.CreateWindowExW.restype = W.HWND
U.DestroyWindow.argtypes = [W.HWND]
U.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
U.DefWindowProcW.restype = LRESULT
U.RegisterRawInputDevices.argtypes = [C.POINTER(RawInputDevice), W.UINT, W.UINT]
U.GetRawInputData.argtypes = [W.HANDLE, W.UINT, C.c_void_p, C.POINTER(W.UINT), W.UINT]
U.GetRawInputData.restype = W.UINT
U.GetMessageW.argtypes = [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT]
U.TranslateMessage.argtypes = [C.POINTER(W.MSG)]
U.DispatchMessageW.argtypes = [C.POINTER(W.MSG)]
U.DispatchMessageW.restype = LRESULT
U.GetKeyState.argtypes = [C.c_int]
U.GetKeyState.restype = C.c_short
U.GetAsyncKeyState.argtypes = [C.c_int]
U.GetAsyncKeyState.restype = C.c_short
U.MapVirtualKeyW.argtypes = [W.UINT, W.UINT]
U.MapVirtualKeyW.restype = W.UINT
U.SetLayeredWindowAttributes.argtypes = [W.HWND, W.COLORREF, C.c_ubyte, W.DWORD]
U.SetLayeredWindowAttributes.restype = W.BOOL
U.ShowWindow.argtypes = [W.HWND, C.c_int]
U.ShowWindow.restype = W.BOOL
U.SetForegroundWindow.argtypes = [W.HWND]
U.SetForegroundWindow.restype = W.BOOL
U.BringWindowToTop.argtypes = [W.HWND]
U.BringWindowToTop.restype = W.BOOL
U.SetActiveWindow.argtypes = [W.HWND]
U.SetActiveWindow.restype = W.HWND
U.SetFocus.argtypes = [W.HWND]
U.SetFocus.restype = W.HWND
U.AttachThreadInput.argtypes = [W.DWORD, W.DWORD, W.BOOL]
U.AttachThreadInput.restype = W.BOOL
U.IsWindow.argtypes = [W.HWND]
U.IsWindow.restype = W.BOOL
U.IsWindowVisible.argtypes = [W.HWND]
U.IsWindowVisible.restype = W.BOOL
U.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(ULONG_PTR)]
U.SendMessageTimeoutW.restype = LRESULT
K.GetCurrentThreadId.restype = W.DWORD
K.GetModuleHandleW.argtypes = [W.LPCWSTR]
K.GetModuleHandleW.restype = W.HMODULE
K.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
K.OpenProcess.restype = W.HANDLE
K.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
K.CloseHandle.argtypes = [W.HANDLE]


LOCK_KEYS = (
    ("num", 0x90, 83),     # VK_NUMLOCK -> HID 83
    ("caps", 0x14, 57),    # VK_CAPITAL -> HID 57
    ("scroll", 0x91, 71),  # VK_SCROLL -> HID 71
)

MODIFIER_VKS = (
    (224, 0xA2),  # LCtrl  -> VK_LCONTROL
    (225, 0xA0),  # LShift -> VK_LSHIFT
    (226, 0xA4),  # LAlt   -> VK_LMENU
    (227, 0x5B),  # LWin   -> VK_LWIN
    (228, 0xA3),  # RCtrl  -> VK_RCONTROL
    (229, 0xA1),  # RShift -> VK_RSHIFT
    (230, 0xA5),  # RAlt   -> VK_RMENU
    (231, 0x5C),  # RWin   -> VK_RWIN
)
MODIFIER_HID_TO_VK = dict(MODIFIER_VKS)
CTRL_FAMILY = MODIFIER_FAMILY[224]
BUTTON_VKS = {1: 0x01, 2: 0x02, 3: 0x04, 4: 0x05, 5: 0x06}
DIRECT_HID_TO_VK = {hid: vk for vk, hid in WIN_VK_DIRECT.items()}
ZERO_SCAN_HID_TO_VK = {hid: vk for vk, hid in WIN_VK_ZERO_SCAN_NAV.items()}

WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
SW_HIDE = 0
SW_SHOW = 5
WM_SYSCOMMAND = 0x0112
SC_MOUSEMENU = 0xF090
SC_KEYMENU = 0xF100
WM_MENUCHAR = 0x0120
MNC_CLOSE = 1
WM_APP_CAPTURE_FOCUS = 0x8001
SMTO_ABORTIFHUNG = 0x0002
DESKTOP_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})


class MonitorInfo(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("rcMonitor", W.RECT), ("rcWork", W.RECT), ("dwFlags", W.DWORD)]


class WindowsBackend(BaseBackend):
    def __init__(self, emit):
        super().__init__(emit)
        self.last = None
        self.raw_absolute = {}
        self.raw_window = None
        self.capture_window = None
        self._prev_foreground = None
        self._elevated = _is_process_elevated()
        self.thread_id = 0
        self.started = threading.Event()
        self.mouse_hook = self.key_hook = None
        self._cursor_shield = WindowsCursorShield()
        self.captured_moves = self.edge_pressure_moves = self.stationary_hook_moves = 0
        self.focus_switches = self.alt_resyncs = 0
        self._altgr_ctrl_route = None
        self._ignored_macro_alt = set()
        self._altgr_passthrough_ctrl = False
        self._dual_delivered_ctrl = False
        # Open from a Win/Alt trigger release until the next click, wheel or key other than a Ctrl mask.
        self._ctrl_mask_window = False
        # Physical VKs whose key-down has been seen and not yet released.
        # Auto-repeat is another down with no up between, so it stays in this set.
        self._phys_down = set()

    def cursor_hidden(self, hidden):
        self._cursor_shield.set_enabled(hidden)
        self.cursor_is_hidden = bool(hidden)

    def focus_token(self):
        hwnd = U.GetForegroundWindow()
        if not hwnd:
            return None
        pid = W.DWORD()
        U.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return int(hwnd), pid.value

    def bounds(self):
        return tuple(U.GetSystemMetrics(k) for k in (76, 77, 78, 79))

    def monitors(self):
        return self.cached_monitors(self.read_monitors)

    def read_monitors(self):
        result = []
        callback = C.WINFUNCTYPE(W.BOOL, W.HANDLE, W.HDC, C.POINTER(W.RECT), W.LPARAM)
        def collect(handle, dc, rect, data):
            r = rect.contents
            result.append(dict(id=str(handle), x=r.left, y=r.top, w=r.right-r.left, h=r.bottom-r.top,
                               primary=r.left == 0 and r.top == 0))
            return True
        fn = callback(collect)
        U.EnumDisplayMonitors.argtypes = [W.HDC, C.POINTER(W.RECT), callback, W.LPARAM]
        U.EnumDisplayMonitors.restype = W.BOOL
        if not U.EnumDisplayMonitors(None, None, fn, 0) or not result:
            raise C.WinError(C.get_last_error())
        return result

    def start(self):
        if self.running:
            return
        self.error = ""
        self.started.clear()
        threading.Thread(target=self.run, daemon=True, name="Windows-input-hooks").start()
        self.started.wait(3)

    def run(self):
        self.thread_id = K.GetCurrentThreadId()
        self._mouse_callback = HOOKPROC(self.mouse_proc)
        self._key_callback = HOOKPROC(self.key_proc)
        self._window_callback = WNDPROC(self.window_proc)
        module = K.GetModuleHandleW(None)
        class_name = f"MouseShareRawInput-{id(self)}"
        registered = False
        try:
            window_class = WindowClass(lpfnWndProc=self._window_callback,
                                       hInstance=module, lpszClassName=class_name)
            registered = bool(U.RegisterClassW(C.byref(window_class)))
            if not registered:
                raise C.WinError(C.get_last_error())
            self.raw_window = U.CreateWindowExW(0, class_name, "", 0, 0, 0, 0, 0,
                                               W.HWND(-3), None, module, None)
            if not self.raw_window:
                raise C.WinError(C.get_last_error())
            # Invisible 1x1 top-level tool window takes foreground focus while
            # controlling a peer so local games (hooks / DirectInput / Alt menu)
            # do not intercept combo keys such as Alt+E / Alt+F.
            self.capture_window = U.CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_LAYERED, class_name, "MouseShareCapture",
                WS_POPUP, 0, 0, 1, 1, None, None, module, None,
            )
            if self.capture_window:
                U.SetLayeredWindowAttributes(self.capture_window, 0, 1, LWA_ALPHA)
            device = RawInputDevice(1, 2, 0x100, self.raw_window)  # RIDEV_INPUTSINK
            if not U.RegisterRawInputDevices(C.byref(device), 1, C.sizeof(device)):
                raise C.WinError(C.get_last_error())
            self.mouse_hook = U.SetWindowsHookExW(14, self._mouse_callback, module, 0)
            self.key_hook = U.SetWindowsHookExW(13, self._key_callback, module, 0)
            if not self.mouse_hook or not self.key_hook:
                raise C.WinError(C.get_last_error())
            self.running = True
            self.started.set()
            msg = W.MSG()
            while self.running and U.GetMessageW(C.byref(msg), None, 0, 0) > 0:
                U.TranslateMessage(C.byref(msg))
                U.DispatchMessageW(C.byref(msg))
        except OSError:
            self.error = tr('无法启动 Windows 原始鼠标输入，请重启 MouseShare')
        finally:
            for hook in (self.mouse_hook, self.key_hook):
                if hook:
                    U.UnhookWindowsHookEx(hook)
            if self.capture_window:
                U.DestroyWindow(self.capture_window)
                self.capture_window = None
            if self.raw_window:
                device = RawInputDevice(1, 2, 1, None)  # RIDEV_REMOVE
                U.RegisterRawInputDevices(C.byref(device), 1, C.sizeof(device))
                U.DestroyWindow(self.raw_window)
                self.raw_window = None
            if registered:
                U.UnregisterClassW(class_name, module)
            self.running = False
            self.captured = False
            self._cursor_shield.set_enabled(False)
            self.started.set()

    def capture(self, enabled):
        if enabled:
            self._cursor_shield.set_enabled(True)
            self._sync_capture_focus(True)
        super().capture(bool(enabled))
        if not enabled:
            self._ignored_macro_alt.clear()
            self._altgr_passthrough_ctrl = False
            self._dual_delivered_ctrl = False
            self._ctrl_mask_window = False
            self._sync_capture_focus(False)
            self._cursor_shield.set_enabled(False)
        self.raw_absolute.clear()
        self.last = None

    def _sync_capture_focus(self, enabled):
        hwnd = self.capture_window
        if not hwnd:
            return
        if not self.thread_id or K.GetCurrentThreadId() == self.thread_id:
            self._apply_capture_focus(enabled)
            return
        result = ULONG_PTR()
        U.SendMessageTimeoutW(
            hwnd, WM_APP_CAPTURE_FOCUS, 1 if enabled else 0, 0,
            SMTO_ABORTIFHUNG, 150, C.byref(result),
        )

    def _focus_window(self, target):
        if not target:
            return False
        if U.SetForegroundWindow(target) and U.GetForegroundWindow() == target:
            return True
        fg = U.GetForegroundWindow()
        fg_tid = U.GetWindowThreadProcessId(fg, None) if fg else 0
        my_tid = K.GetCurrentThreadId()
        attached = False
        try:
            if fg_tid and fg_tid != my_tid:
                attached = bool(U.AttachThreadInput(fg_tid, my_tid, True))
            U.BringWindowToTop(target)
            U.SetForegroundWindow(target)
            U.SetActiveWindow(target)
            U.SetFocus(target)
        finally:
            if attached:
                U.AttachThreadInput(fg_tid, my_tid, False)
        return U.GetForegroundWindow() == target

    def _apply_capture_focus(self, enabled):
        hwnd = self.capture_window
        if not hwnd:
            return
        if enabled:
            fg = U.GetForegroundWindow()
            if fg and fg != hwnd:
                self._prev_foreground = fg
            U.ShowWindow(hwnd, SW_SHOW)
            if self._focus_window(hwnd):
                self.focus_switches += 1
        else:
            prev = self._prev_foreground
            self._prev_foreground = None
            was_ours = U.GetForegroundWindow() == hwnd
            U.ShowWindow(hwnd, SW_HIDE)
            if was_ours and prev and prev != hwnd and U.IsWindow(prev) and U.IsWindowVisible(prev):
                self._focus_window(prev)

    def window_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_APP_CAPTURE_FOCUS:
            self._apply_capture_focus(bool(wparam))
            return 0
        if hwnd == self.capture_window:
            if msg == WM_SYSCOMMAND and (wparam & 0xFFF0) in (SC_KEYMENU, SC_MOUSEMENU):
                return 0
            if msg == WM_MENUCHAR:
                return MNC_CLOSE << 16
        if msg == 0x00FF:  # WM_INPUT
            try:
                size = W.UINT()
                header_size = C.sizeof(RawInputHeader)
                if U.GetRawInputData(lparam, 0x10000003, None, C.byref(size), header_size) != 0:
                    raise OSError("Raw input size unavailable")
                if not header_size <= size.value <= 65536:
                    raise OSError("Invalid raw input size")
                buffer = C.create_string_buffer(size.value)
                count = U.GetRawInputData(lparam, 0x10000003, buffer, C.byref(size), header_size)
                if count != size.value:
                    raise OSError("Raw input read failed")
                if count >= C.sizeof(RawMouseInput):
                    packet = C.cast(buffer, C.POINTER(RawMouseInput)).contents
                    if packet.header.dwType == 0 and packet.header.dwSize == count:
                        self.raw_motion(packet.mouse, packet.header.hDevice)
            except Exception:
                self.capture(False)
                self.emit({"type": "command", "action": "panic"})
        # Required for foreground WM_INPUT cleanup, also handles window creation.
        return U.DefWindowProcW(hwnd, msg, wparam, lparam)

    def raw_motion(self, mouse, device):
        if mouse.ulExtraInformation == MARKER:
            return
        dx, dy = mouse.lLastX, mouse.lLastY
        if mouse.usFlags & 1:  # absolute devices (tablets / some remote sessions)
            metrics = (76, 77, 78, 79) if mouse.usFlags & 2 else (None, None, 0, 1)
            width, height = U.GetSystemMetrics(metrics[2]), U.GetSystemMetrics(metrics[3])
            point = (dx * max(1, width - 1) / 65535, dy * max(1, height - 1) / 65535)
            previous = self.raw_absolute.get(device)
            self.raw_absolute[device] = point
            if previous is None:
                return
            dx, dy = point[0] - previous[0], point[1] - previous[1]
        if dx or dy:
            # Raw deltas remain available at the screen edge. The LL hook below
            # suppresses the local pointer; no recenter/warp is involved.
            x = y = 0
            if not self.captured:
                point = W.POINT()
                if not U.GetCursorPos(C.byref(point)):
                    return
                x, y = point.x, point.y
                left, top, width, height = self.monitor_at((x, y))
                # A clamped cursor (or a missing first hook baseline) has zero
                # screen displacement even while the device pushes outward.
                # Only supplement edge pressure; regular local movement stays
                # on the LL hook to avoid duplicate motion/takeover events.
                if not (dx < 0 and x <= left+2 or dx > 0 and x >= left+width-3
                        or dy < 0 and y <= top+2 or dy > 0 and y >= top+height-3):
                    return
                self.edge_pressure_moves += 1
            else:
                self.captured_moves += 1
            self.physical({"type": "move", "x": x, "y": y, "dx": dx, "dy": dy})

    def mouse_proc(self, code, msg, pointer):
        if code < 0:
            return U.CallNextHookEx(None, code, msg, pointer)
        try:
            data = C.cast(pointer, C.POINTER(MouseHook)).contents
            if data.dwExtraInfo == MARKER:
                self._diagnose_button("self_injected_ignored", msg, data)
                if msg == 0x0200 and not self.captured:
                    # Our tagged return/injection establishes the coordinate
                    # baseline, while remaining invisible to physical input.
                    self.last = (data.pt.x, data.pt.y)
                return U.CallNextHookEx(None, code, msg, pointer)
            injected = bool(data.flags & 0x03)
            # Button-up, move and wheel must not end a text-cancel guard.
            # Only a physical button press means the user took over.
            if not injected and msg in (0x0201, 0x0204, 0x0207, 0x020B):
                owner = self._text_owner()
                if owner is not None:
                    owner.end_local_text_hold()
            if injected and not (self.captured and self.forward_injected):
                self._diagnose_button("injected_ignored", msg, data)
                return U.CallNextHookEx(None, code, msg, pointer)
            x, y = data.pt.x, data.pt.y
            if msg == 0x0200:
                if self.captured:
                    return 1
                dx, dy = (0, 0) if self.last is None else (x - self.last[0], y - self.last[1])
                stationary = self.last == (x, y)
                self.last = (x, y)
                if stationary:
                    self.stationary_hook_moves += 1
                    return U.CallNextHookEx(None, code, msg, pointer)
                event = {"type": "move", "x": x, "y": y, "dx": dx, "dy": dy}
            elif msg in (0x020A, 0x020E):
                amount = C.c_short(data.mouseData >> 16).value / 120
                event = {"type": "scroll", "dx": amount if msg == 0x020E else 0,
                         "dy": amount if msg == 0x020A else 0}
            else:
                buttons = {0x0201: (1, True), 0x0202: (1, False), 0x0204: (2, True),
                           0x0205: (2, False), 0x0207: (3, True), 0x0208: (3, False)}
                if msg in (0x020B, 0x020C):
                    button, down = (4 if (data.mouseData >> 16) == 1 else 5), msg == 0x020B
                elif msg in buttons:
                    button, down = buttons[msg]
                else:
                    return U.CallNextHookEx(None, code, msg, pointer)
                event = {"type": "button", "button": button, "down": down}
            if event["type"] != "move":
                # A click or wheel turn is new input: a later Ctrl is not the trigger's menu mask.
                self._ctrl_mask_window = False
            if injected:
                if self.forwarded_injected(event):
                    self._diagnose_button("forwarded_injected", msg, data)
                    if self.macro_diagnostics and event["type"] != "move":
                        self._log_mouse("forwarded_injected", msg, data, injected, event)
                    return 1
            elif self.passthrough(event):
                self._diagnose_button("passthrough", msg, data)
                if self.macro_diagnostics and event["type"] == "button":
                    self._log_mouse("passthrough", msg, data, injected, event)
                return U.CallNextHookEx(None, code, msg, pointer)
            elif self.physical(event):
                self._diagnose_button("physical", msg, data)
                if self.macro_diagnostics and event["type"] == "button" and event["button"] in self.passthrough_buttons:
                    self._log_mouse("physical_trigger_blocked", msg, data, injected, event)
                return 1
        except Exception:
            self.captured = False
            self.emit({"type": "command", "action": "panic"})
        return U.CallNextHookEx(None, code, msg, pointer)

    def _diagnose_button(self, result, msg, data):
        if not self.captured or msg not in (0x0207, 0x0208, 0x020B, 0x020C):
            return
        button = 3 if msg in (0x0207, 0x0208) else (4 if data.mouseData >> 16 == 1 else 5)
        diagnostics.record("mouse_hook", result=result, flags=data.flags, injected=bool(data.flags & 3),
                           button=button, down=msg in (0x0207, 0x020B))

    def _log_mouse(self, action, msg, data, injected, event):
        if not (self.captured and self.forward_injected):
            return
        macro_log.record(
            "mouse",
            action=action,
            captured=bool(self.captured),
            msg=f"0x{msg:04X}",
            flags=f"0x{data.flags:02X}",
            injected=bool(injected),
            button=event.get("button") if event else None,
            down=event.get("down") if event else None,
        )

    def _log_key(self, action, msg, data, injected, down, key):
        """Record macro routing while sharing; never the identity of character keys or text."""
        if self.captured:
            diagnostics.hook(action, data.vkCode, data.scanCode, data.flags, down, key)
        if not (self.macro_diagnostics and self.captured and self.forward_injected):
            return
        fake_ctrl = is_altgr_fake_ctrl(data.vkCode, data.scanCode)
        mask = data.vkCode in MENU_MASK_VKS
        trigger = key in self.passthrough_keys or key in self.active_passthrough_keys
        if not (injected or trigger or fake_ctrl or mask or key is None):
            return
        fields = dict(
            action=action,
            msg=f"0x{msg:04X}",
            flags=f"0x{data.flags:02X}",
            injected=bool(injected),
            down=bool(down),
            active_passthrough=sorted(self.active_passthrough_keys & KEYS),
            forwarded_mods=sorted(k for k in self.forwarded_keys if k in MODIFIERS),
            phys_mods=sorted(k for k in self.keys if k in MODIFIERS),
        )
        if (data.vkCode in WINDOWS_KEYS and key in KEYS and (key in MODIFIERS or trigger or fake_ctrl)) or mask:
            fields.update(vk=f"0x{data.vkCode:02X}", scan=f"0x{data.scanCode:X}", key=key)
        else:
            fields["kind"] = "other"  # Character, text (VK_PACKET) or unmapped key: no vk/scan.
        macro_log.record("key", **fields)

    def _handle_altgr_fake_ctrl_passthrough(self, down):
        if not self.captured:
            return False
        if down:
            if self.forward_injected and self.should_passthrough({"type": "key", "key": 230, "down": True}):
                if not self._altgr_passthrough_ctrl:
                    self.input_boundary(CTRL_FAMILY)
                self._altgr_passthrough_ctrl = True
                return True
            return False
        if self._altgr_passthrough_ctrl or 230 in self.active_passthrough_keys:
            self._altgr_passthrough_ctrl = False
            self.release_trigger_family(CTRL_FAMILY, release={224})
            return True
        return False

    def passthrough_extra_keys(self):
        return frozenset((224,)) if self._altgr_passthrough_ctrl else frozenset()

    def _should_dual_deliver_ctrl(self, key, down):
        """Let AHK's default Ctrl MenuMaskKey (vk11/sc1D) reach local OS while also forwarding."""
        if key != 224:
            return False
        if not down:
            # The local OS saw the press, so it must see the release, whatever was pressed since.
            if self._dual_delivered_ctrl:
                self._dual_delivered_ctrl = False
                return True
            return False
        if self.keys & CTRL:
            return False
        if self.active_passthrough_keys & (ALT | META):
            self._dual_delivered_ctrl = True
            return True
        if not self.active_passthrough_keys and self._ctrl_mask_window:
            self._ctrl_mask_window = False
            self._dual_delivered_ctrl = True
            return True
        return False

    def _resync_alt_key(self):
        ralt_down = bool(U.GetAsyncKeyState(0xA5) & 0x8000)
        lalt_down = bool(U.GetAsyncKeyState(0xA4) & 0x8000)
        if not self.forward_injected:
            return 230 if ralt_down else 226
        if ralt_down and not lalt_down:
            return None if 230 in self.passthrough_keys else 230
        if lalt_down and not ralt_down:
            return None if 226 in self.passthrough_keys else 226
        if ralt_down:
            if 230 in self.passthrough_keys and 226 not in self.passthrough_keys:
                return 226
            return None if 230 in self.passthrough_keys else 230
        return None if 226 in self.passthrough_keys else 226

    def _text_owner(self):
        owner = getattr(self.emit, "__self__", None)
        if owner is not None and hasattr(owner, "text_overflow_hold"):
            return owner
        return None

    def _text_guard(self, injected, vk, scan, down):
        """Drop injected text a cancelled share is still emitting.

        A physical key-up, including the trigger release, does not end the guard.
        A new physical key press does. Auto-repeat of a key already in _phys_down
        does not: the macro trigger is often still held when the cancel happens.
        If that key-up is lost, only the next down of the same VK fails to end
        the guard, and the original deadline still does. Injected non-text keys
        are not swallowed and do not end the guard. Code units are not logged.
        """
        owner = self._text_owner()
        if owner is None:
            return None
        action, unit = packet_hook_action(vk, scan, down)
        if not injected:
            if not down:
                self._phys_down.discard(vk)
            elif vk not in self._phys_down:
                self._phys_down.add(vk)
                owner.end_local_text_hold()
            return None
        if action in {"text", "swallow"} and owner.swallow_cancelled_text(action, unit):
            return "drop"
        if action == "swallow":
            return owner.take_cancelled_up()
        if action == "text" and owner._text_cancel_low:
            return owner.take_cancelled_low(unit)
        return None

    def key_proc(self, code, msg, pointer):
        if code >= 0:
            try:
                data = C.cast(pointer, C.POINTER(KeyHook)).contents
                down = msg in (0x0100, 0x0104)
                if self.captured and data.dwExtraInfo == MARKER:
                    diagnostics.hook("self_injected_ignored", data.vkCode, data.scanCode, data.flags, down,
                                     decode_windows_key(data.vkCode, data.scanCode, data.flags))
                if data.dwExtraInfo != MARKER:
                    injected = bool(data.flags & 0x12)
                    # Windows marks AltGr's synthetic Ctrl with scan bit 0x200. Only
                    # forward the physical RAlt. A genuine Ctrl has its own HID state.
                    if is_altgr_fake_ctrl(data.vkCode, data.scanCode):
                        # If the local desktop saw the prefix before capture, it
                        # still needs its release after crossing the screen edge.
                        local = self._altgr_ctrl_route == "local" or not self.captured
                        if self.captured and self._handle_altgr_fake_ctrl_passthrough(down):
                            local = True
                        self._altgr_ctrl_route = ("local" if local else "blocked") if down else None
                        if not local:
                            self._log_key("altgr_fake_ctrl_filtered", msg, data, injected, down, 224)
                            return 1
                        self._log_key("altgr_fake_ctrl_passthrough", msg, data, injected, down, 224)
                        return U.CallNextHookEx(None, code, msg, pointer)
                    if self._text_guard(injected, data.vkCode, data.scanCode, down) == "drop":
                        return 1
                    if not injected:
                        self._ctrl_mask_window = False
                    elif self.captured and not self.forward_injected:
                        key = decode_windows_key(data.vkCode, data.scanCode, data.flags)
                        if key in ALT:
                            if down:
                                self._ignored_macro_alt.add(key)
                            else:
                                self._ignored_macro_alt.discard(key)
                        self._log_key("injected_ignored", msg, data, injected, down, key)
                    if not injected or (self.captured and self.forward_injected):
                        key = decode_windows_key(data.vkCode, data.scanCode, data.flags, U.MapVirtualKeyW)
                        event = {"type": "key", "key": key, "down": down} if key else None
                        if injected:
                            if key != 224 and data.vkCode not in MENU_MASK_VKS:
                                self._ctrl_mask_window = False
                            action, unit = packet_hook_action(data.vkCode, data.scanCode, down)
                            if action == "text" and self.forwarded_injected({"type": "text", "unit": unit}):
                                # Log as other: the unit is the character and must not be recorded.
                                owner = self._text_owner()
                                unsupported = owner is not None and owner.text_forward_supported() is False
                                self._log_key(
                                    "dropped_text_unsupported" if unsupported else "forwarded_injected",
                                    msg, data, injected, down, None)
                                return 1
                            if action == "text":
                                owner = self._text_owner()
                                if owner is not None and owner.swallow_cancelled_text("text", unit):
                                    return 1
                            if action == "swallow":
                                self._log_key("swallowed_unmapped_injected", msg, data, injected, down, None)
                                return 1
                            route = self.passthrough_injected(event) if event else None
                            if route == "local":
                                self._log_key("passthrough_injected", msg, data, injected, down, key)
                                return U.CallNextHookEx(None, code, msg, pointer)
                            if route == "drop":
                                self._log_key("dropped_injected", msg, data, injected, down, key)
                                return 1
                            if event and self.forwarded_injected(event):
                                if self._should_dual_deliver_ctrl(key, down):
                                    self._log_key("dual_delivered_ctrl", msg, data, injected, down, key)
                                    return U.CallNextHookEx(None, code, msg, pointer)
                                self._log_key("forwarded_injected", msg, data, injected, down, key)
                                return 1
                            if key is None and self.captured:
                                if data.vkCode in MENU_MASK_VKS:
                                    self._log_key("menu_mask_passthrough", msg, data, injected, down, None)
                                    return U.CallNextHookEx(None, code, msg, pointer)
                                self._log_key("swallowed_unmapped_injected", msg, data, injected, down, None)
                                return 1
                        else:
                            if event and self.passthrough(event):
                                if not down and key in (ALT | META):
                                    self._ctrl_mask_window = True
                                self._log_key("passthrough", msg, data, injected, down, key)
                                return U.CallNextHookEx(None, code, msg, pointer)
                            if (self.captured and event and event["down"] and (data.flags & 0x20)
                                    and key not in ALT and not (self.keys & ALT)
                                    # A forwarded or locally ignored macro Alt has its own release.
                                    # Resync would invent a physical Alt with no matching release.
                                    and not (self.forwarded_keys & ALT) and not self._ignored_macro_alt
                                    and not (self.active_passthrough_keys & ALT)):
                                alt_key = self._resync_alt_key()
                                if alt_key:
                                    self.alt_resyncs += 1
                                    self.physical({"type": "key", "key": alt_key, "down": True})
                            if event and self.physical(event):
                                self._log_key("physical", msg, data, injected, down, key)
                                return 1
                            if key is None and self.captured:
                                self._log_key("swallowed_unmapped", msg, data, injected, down, None)
                                return 1
                            self._log_key("local_pass", msg, data, injected, down, key)
            except Exception:
                self.captured = False
                self.emit({"type": "command", "action": "panic"})
        return U.CallNextHookEx(None, code, msg, pointer)

    def send(self, value):
        if U.SendInput(1, C.byref(value), C.sizeof(Input)) != 1:
            raise OSError("SendInput blocked (check application privilege level)")

    def move(self, x, y):
        # Absolute virtual-desktop coordinates work with Windows display scaling.
        left, top = U.GetSystemMetrics(76), U.GetSystemMetrics(77)
        width, height = U.GetSystemMetrics(78), U.GetSystemMetrics(79)
        value = Input(type=0)
        value.mi = MouseInput(round((x - left) * 65535 / max(1, width - 1)),
                              round((y - top) * 65535 / max(1, height - 1)),
                              0, 0x8000 | 0x4000 | 0x2000 | 0x0001, 0, MARKER)
        self.send(value)

    def text_unit(self, unit):
        if type(unit) is not int or not 0 <= unit <= 0xFFFF:
            return
        with self.inject_lock:
            for vk, scan, flags in unicode_key_inputs(unit):
                value = Input(type=1)
                value.ki = KeyInput(vk, scan, flags, 0, MARKER)
                self.send(value)

    def mask_action_menu(self):
        # An unassigned virtual key, tagged like all our own SendInput events.
        vk = min(MENU_MASK_VKS)
        for flags in (0, 0x0002):
            value = Input(type=1)
            value.ki = KeyInput(vk, 0, flags, 0, MARKER)
            self.send(value)

    def key(self, key, down):
        scan = HID_TO_WIN.get(key)
        if scan is None:
            return
        with self.inject_lock:
            flags = 0x0008 | (0x0001 if scan & 0xE000 else 0) | (0 if down else 0x0002)
            value = Input(type=1)
            value.ki = KeyInput(0, scan & 0xFF, flags, 0, MARKER)
            self.send(value)
            self.injected_keys.add(key) if down else self.injected_keys.discard(key)

    def _hid_to_vk(self, hid):
        vk = MODIFIER_HID_TO_VK.get(hid) or DIRECT_HID_TO_VK.get(hid) or ZERO_SCAN_HID_TO_VK.get(hid)
        if vk:
            return vk
        scan = HID_TO_WIN.get(hid)
        if scan is None:
            return 0
        return int(U.MapVirtualKeyW(scan, 3) or U.MapVirtualKeyW(scan & 0xFF, 1))

    def reconcile_physical(self):
        for key in tuple(self.keys):
            vk = self._hid_to_vk(key)
            if vk and not (U.GetAsyncKeyState(vk) & 0x8000):
                self._phys_down.discard(vk)
                self.recovered_releases += 1
                self.physical({"type": "key", "key": key, "down": False})
        for button in tuple(self.buttons):
            vk = BUTTON_VKS.get(button)
            if vk and not (U.GetAsyncKeyState(vk) & 0x8000):
                self.recovered_releases += 1
                self.physical({"type": "button", "button": button, "down": False, "_synthetic": True})

    def macro_modifiers_held(self):
        # Include triggers that normal edge handoff deliberately leaves local.
        return any(U.GetAsyncKeyState(vk) & 0x8000 for _, vk in MODIFIER_VKS)

    def active_modifiers(self):
        active = []
        for hid, vk in MODIFIER_VKS:
            if U.GetAsyncKeyState(vk) & 0x8000:
                if hid not in self.keys and (
                    (self.forward_injected and hid in self.passthrough_keys)
                    or hid in self._ignored_macro_alt
                    or (hid == 224 and self._altgr_ctrl_route)
                ):
                    continue
                active.append(hid)
                self.keys.add(hid)
            else:
                self.keys.discard(hid)
        return active

    def is_elevated(self):
        return bool(self._elevated)

    def _exe_for_pid(self, pid):
        exe = ""
        handle = K.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                text = C.create_unicode_buffer(32768)
                size = W.DWORD(len(text))
                if K.QueryFullProcessImageNameW(handle, 0, text, C.byref(size)):
                    exe = text.value.rsplit("\\", 1)[-1]
            finally:
                K.CloseHandle(handle)
        return exe

    def foreground_elevated(self):
        if self._elevated:
            return False, ""
        hwnd = U.GetForegroundWindow()
        if not hwnd or hwnd == self.capture_window:
            return False, ""
        class_name = C.create_unicode_buffer(256)
        U.GetClassNameW(hwnd, class_name, 256)
        if class_name.value in DESKTOP_CLASSES:
            return False, ""
        pid = W.DWORD()
        U.GetWindowThreadProcessId(hwnd, C.byref(pid))
        if not pid.value or not is_pid_elevated(pid.value, self_elevated=False):
            return False, ""
        return True, self._exe_for_pid(pid.value)

    def lock_states(self):
        return {name: bool(U.GetKeyState(vk) & 1) for name, vk, _ in LOCK_KEYS}

    def sync_locks(self, states):
        if not states:
            return
        with self.inject_lock:
            current = self.lock_states()
            for name, _, hid in LOCK_KEYS:
                desired = states.get(name)
                if type(desired) is bool and current.get(name) != desired:
                    self.key(hid, True)
                    self.key(hid, False)

    def button(self, button, down):
        with self.inject_lock:
            flags = {1: (2, 4), 2: (8, 16), 3: (32, 64), 4: (128, 256), 5: (128, 256)}
            value = Input(type=0)
            value.mi = MouseInput(0, 0, (1 if button == 4 else 2) if button >= 4 else 0,
                                  flags[button][0 if down else 1], 0, MARKER)
            self.send(value)
            self.injected_buttons.add(button) if down else self.injected_buttons.discard(button)

    def scroll(self, dx, dy):
        for amount, flags in ((dx, 0x1000), (dy, 0x0800)):
            if amount:
                value = Input(type=0)
                value.mi = MouseInput(0, 0, int(amount * 120) & 0xFFFFFFFF, flags, 0, MARKER)
                self.send(value)

    def foreground(self):
        hwnd = U.GetForegroundWindow()
        if not hwnd or hwnd == self.capture_window:
            return "", False
        class_name = C.create_unicode_buffer(256)
        U.GetClassNameW(hwnd, class_name, 256)
        if class_name.value in DESKTOP_CLASSES:
            return "", False
        pid = W.DWORD()
        U.GetWindowThreadProcessId(hwnd, C.byref(pid))
        exe = self._exe_for_pid(pid)
        rect = W.RECT()
        info = MonitorInfo(cbSize=C.sizeof(MonitorInfo))
        monitor = U.MonitorFromWindow(hwnd, 2)
        fullscreen = False
        if U.GetWindowRect(hwnd, C.byref(rect)) and U.GetMonitorInfoW(monitor, C.byref(info)):
            screen = info.rcMonitor
            fullscreen = (abs(rect.left - screen.left) <= 2 and abs(rect.top - screen.top) <= 2
                          and abs(rect.right - screen.right) <= 2 and abs(rect.bottom - screen.bottom) <= 2)
        return exe, fullscreen

    def desktop_active(self):
        desktop = U.OpenInputDesktop(0, False, 1)
        if not desktop:
            return False
        try:
            name = C.create_unicode_buffer(256)
            needed = W.DWORD()
            return bool(U.GetUserObjectInformationW(desktop, 2, name, C.sizeof(name), C.byref(needed))
                        and name.value.casefold() == "default")
        finally:
            U.CloseDesktop(desktop)

    def stop(self):
        super().stop()
        if self.thread_id:
            U.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)

