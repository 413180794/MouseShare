"""Exercise Win32 callback entry points without injecting desktop input."""
import ctypes
import sys
from types import SimpleNamespace

import pytest

from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import MARKER

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Win32 mouse callbacks')


def source(tmp_path, monkeypatch, side='right', point=(1919, 500)):
    import mouseshare.input.windows as native

    class Shield:
        def set_enabled(self, enabled):
            pass

    monkeypatch.setattr(native, 'WindowsCursorShield', Shield)
    settings = Settings(tmp_path)
    settings.set(side=side)
    engine = Engine(settings)
    backend = engine.backend = native.WindowsBackend(engine.enqueue)
    backend.running = True
    monkeypatch.setattr(backend, 'bounds', lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(backend, 'monitors', lambda: [
        dict(id='test', x=0, y=0, w=1920, h=1080, primary=True)])
    messages = []
    engine.session = SimpleNamespace(peer_name='Test', peer_features=[],
                                     send=lambda message: messages.append(message) or True)
    engine.peer_available = True
    cursor = list(point)

    def position(pointer):
        p = ctypes.cast(pointer, ctypes.POINTER(native.W.POINT)).contents
        p.x, p.y = cursor
        return 1

    monkeypatch.setattr(native.U, 'GetCursorPos', position)

    def hook(x, y, marker=0):
        value = native.MouseHook(dwExtraInfo=marker)
        value.pt.x, value.pt.y = x, y
        return backend.mouse_proc(0, 0x0200, ctypes.addressof(value))

    def warp(x, y):
        cursor[:] = [round(x), round(y)]
        hook(*cursor, MARKER)

    monkeypatch.setattr(backend, 'move', warp)

    def raw(dx, dy):
        backend.raw_motion(native.RawMouse(lLastX=dx, lLastY=dy), 0)

    def drain():
        while engine.events:
            engine.handle(engine.events.popleft())

    return engine, backend, hook, raw, drain, cursor, messages


@pytest.mark.parametrize('side,point,delta', [
    ('right', (1919, 500), (12, 0)), ('left', (0, 500), (-12, 0)),
    ('top', (700, 0), (0, -12)), ('bottom', (700, 1079), (0, 12)),
])
def test_first_edge_sample_and_continued_pressure_enter_without_retreat(tmp_path, monkeypatch, side, point, delta):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch, side, point)
    backend.capture(False)  # Return/startup invalidates the hook coordinate baseline.
    hook(*point)
    drain()
    assert engine.state == 'local'
    raw(*delta)  # Same cursor pixel, with real outward device movement.
    hook(*point)  # A zero-displacement hook must not cancel the raw direction.
    drain()
    assert engine.state == 'pending' and backend.captured
    assert messages[-1]['type'] == 'enter'
    assert engine.handoff_attempts == 1


def test_peer_becomes_ready_while_cursor_stays_clamped(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    engine.peer_available = False
    for _ in range(3):
        hook(*cursor)
        raw(8, 0)
        drain()
    assert engine.state == 'local'
    engine.peer_available = True
    raw(8, 0)
    drain()
    assert engine.state == 'pending' and engine.handoff_attempts == 1


def test_own_return_warp_seeds_hook_baseline_without_physical_input(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    backend.capture(False)
    backend.move(1911, 500)
    assert not engine.events
    hook(1919, 500)  # First move after return, including absolute/touchpad devices.
    drain()
    assert engine.state == 'pending' and messages[-1]['type'] == 'enter'


def test_repeated_native_callbacks_return_and_reenter_without_retreat(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    for _ in range(25):
        cursor[:] = [1919, 500]
        hook(*cursor)
        raw(8, 0)
        drain()
        assert engine.state == 'pending'
        engine.receive(dict(type='entered'))
        raw(12, 0)
        drain()
        assert engine.state == 'sending' and messages[-1] == dict(type='move', dx=12, dy=0)
        engine.receive(dict(type='return', position=0.5))
        assert engine.state == 'local' and not backend.captured
    assert engine.handoff_attempts == 25


def test_local_raw_fallback_has_no_duplicate_center_motion_or_inward_bounce(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch, point=(900, 500))
    hook(880, 500)
    hook(900, 500)
    drain()
    raw(20, 0)
    assert not engine.events
    cursor[:] = [1919, 500]
    raw(-8, 0)
    raw(0, 8)
    raw(0, 0)
    assert not engine.events and engine.state == 'local'


def test_local_raw_fallback_preserves_held_input_and_game_protection(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    backend.buttons.add(1)
    raw(8, 0)
    drain()
    assert engine.state == 'local'
    backend.buttons.clear()
    engine.manual_game = True
    raw(8, 0)
    drain()
    assert engine.state == 'local'
    engine.manual_game = False
    raw(8, 0)
    drain()
    assert engine.state == 'pending'


def test_return_discards_old_raw_motion_and_inset_pressure_without_bouncing(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    raw(100, 0)  # Queued in the previous capture generation.
    engine.receive(dict(type='return', position=0.5))
    drain()
    raw(100, 0)  # The source cursor is still at the return inset, away from the edge.
    drain()
    assert engine.state == 'local' and engine.handoff_attempts == 1
    cursor[:] = [1919, 500]
    hook(*cursor)
    drain()
    assert engine.state == 'pending' and engine.handoff_attempts == 2


def test_raw_edge_pressure_uses_native_negative_monitor_coordinates(tmp_path, monkeypatch):
    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch, point=(-1, 500))
    monkeypatch.setattr(backend, 'bounds', lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(backend, 'monitors', lambda: [
        dict(id='negative', x=-1920, y=0, w=1920, h=1080, primary=True)])
    raw(8, 0)
    drain()
    assert engine.state == 'pending' and engine.health()['edge_pressure_moves'] == 1


def test_tagged_raw_and_own_warps_never_trigger_handoff(tmp_path, monkeypatch):
    from mouseshare.input.windows import RawMouse

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    hook(*cursor, MARKER)
    backend.raw_motion(RawMouse(lLastX=50, ulExtraInformation=MARKER), 0)
    drain()
    assert engine.state == 'local' and engine.handoff_attempts == 0
    assert engine.health()['edge_pressure_moves'] == 0


def test_windows_macro_forwarding_and_trigger_passthrough_hooks(tmp_path, monkeypatch):
    from mouseshare.input.windows import KeyHook, MouseHook, U

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'MapVirtualKeyW', lambda vk, mode: {0x12: 0x38, 0x51: 0x10}.get(vk, 0))

    # Enter sending state on peer.
    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()

    # Default off: third-party injected Alt+Q and left click are ignored (passed locally, not sent).
    alt_inj = KeyHook(vkCode=0x12, scanCode=0, flags=0x10, dwExtraInfo=0)
    click_inj = MouseHook(flags=1, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(alt_inj)) == 0
    assert backend.mouse_proc(0, 0x0201, ctypes.addressof(click_inj)) == 0
    drain()
    assert messages == []

    # Enable macro compatibility + passthrough for X1 and F1.
    backend.configure(forward_injected=True, passthrough_triggers=['X1', 'F1'])

    # Physical triggers pass through to local macro software without being forwarded to peer.
    x1_down = MouseHook(mouseData=1 << 16, flags=0, dwExtraInfo=0)
    x1_up = MouseHook(mouseData=1 << 16, flags=0, dwExtraInfo=0)
    f1_down = KeyHook(vkCode=0x70, scanCode=0x3B, flags=0, dwExtraInfo=0)
    assert backend.mouse_proc(0, 0x020B, ctypes.addressof(x1_down)) == 0
    assert backend.mouse_proc(0, 0x020C, ctypes.addressof(x1_up)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(f1_down)) == 0
    drain()
    assert messages == []

    # Own MARKER-tagged injections are still ignored to prevent loops.
    own_key = KeyHook(vkCode=0x51, scanCode=0x10, flags=0x10, dwExtraInfo=MARKER)
    own_click = MouseHook(flags=1, dwExtraInfo=MARKER)
    assert backend.key_proc(0, 0x0100, ctypes.addressof(own_key)) == 0
    assert backend.mouse_proc(0, 0x0201, ctypes.addressof(own_click)) == 0
    drain()
    assert messages == []

    # Third-party injected Alt+Q (with scanCode=0 VK fallback) + click are forwarded and swallowed.
    q_inj = KeyHook(vkCode=0x51, scanCode=0, flags=0x10, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(alt_inj)) == 1
    assert backend.key_proc(0, 0x0104, ctypes.addressof(q_inj)) == 1
    assert backend.key_proc(0, 0x0105, ctypes.addressof(q_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(alt_inj)) == 1
    assert backend.mouse_proc(0, 0x0201, ctypes.addressof(click_inj)) == 1
    assert backend.mouse_proc(0, 0x0202, ctypes.addressof(click_inj)) == 1
    assert backend.mouse_proc(0, 0x0200, ctypes.addressof(click_inj)) == 1
    drain()
    assert messages == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
        dict(type='button', button=1, down=True),
        dict(type='button', button=1, down=False),
    ]

    # Once returned to local, third-party injected input is ignored again.
    engine.receive(dict(type='return', position=0.5))
    messages.clear()
    assert backend.key_proc(0, 0x0100, ctypes.addressof(q_inj)) == 0
    assert backend.mouse_proc(0, 0x0201, ctypes.addressof(click_inj)) == 0
    drain()
    assert messages == []


def test_windows_modifier_passthrough_ctrl_tab_pause_and_release(tmp_path, monkeypatch):
    from mouseshare.input.windows import KeyHook, MouseHook, U

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(
        U, 'MapVirtualKeyW',
        lambda vk, mode: {0x11: 0x1D, 0x12: 0x38, 0x09: 0x0F, 0x51: 0x10}.get(vk, 0),
    )

    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()

    backend.configure(forward_injected=True, passthrough_triggers=['右Alt', '右Ctrl', 'Pause', '右键'])

    # Physical RAlt down/up (WM_SYSKEYDOWN / WM_KEYUP) passes completely to local macro software.
    ralt_down = KeyHook(vkCode=0xA5, scanCode=0x38, flags=1, dwExtraInfo=0)
    ralt_up = KeyHook(vkCode=0xA5, scanCode=0x38, flags=0x81, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
    # Macro emits Alt+Q while RAlt is held.
    lalt_inj = KeyHook(vkCode=0x12, scanCode=0, flags=0x10, dwExtraInfo=0)
    q_inj = KeyHook(vkCode=0x51, scanCode=0, flags=0x10, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(lalt_inj)) == 1
    assert backend.key_proc(0, 0x0104, ctypes.addressof(q_inj)) == 1
    assert backend.key_proc(0, 0x0105, ctypes.addressof(q_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lalt_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 0
    drain()
    assert messages == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
    ]
    assert not backend.keys and not backend.active_passthrough_keys

    # Physical RCtrl down/up passes through; macro emits Ctrl+Tab completely to B.
    messages.clear()
    rctrl_down = KeyHook(vkCode=0xA3, scanCode=0x1D, flags=1, dwExtraInfo=0)
    rctrl_up = KeyHook(vkCode=0xA3, scanCode=0x1D, flags=0x81, dwExtraInfo=0)
    lctrl_inj = KeyHook(vkCode=0x11, scanCode=0, flags=0x10, dwExtraInfo=0)
    tab_inj = KeyHook(vkCode=0x09, scanCode=0, flags=0x10, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0100, ctypes.addressof(rctrl_down)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(lctrl_inj)) == 1
    assert backend.key_proc(0, 0x0100, ctypes.addressof(tab_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(tab_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lctrl_inj)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(rctrl_up)) == 0
    drain()
    assert messages == [
        dict(type='key', key=224, down=True),
        dict(type='key', key=43, down=True),
        dict(type='key', key=43, down=False),
        dict(type='key', key=224, down=False),
    ]
    assert not backend.keys and not backend.active_passthrough_keys

    # Physical Pause (vkCode=0x13, scanCode=0x45) passes through without colliding with NumLock (0xE045).
    messages.clear()
    pause_down = KeyHook(vkCode=0x13, scanCode=0x45, flags=0, dwExtraInfo=0)
    pause_up = KeyHook(vkCode=0x13, scanCode=0x45, flags=0x80, dwExtraInfo=0)
    numlock_down = KeyHook(vkCode=0x90, scanCode=0x45, flags=1, dwExtraInfo=0)
    numlock_up = KeyHook(vkCode=0x90, scanCode=0x45, flags=0x81, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0100, ctypes.addressof(pause_down)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(pause_up)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(numlock_down)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(numlock_up)) == 1
    drain()
    assert messages == [dict(type='key', key=83, down=True), dict(type='key', key=83, down=False)]

    # Right click passes through when configured, while left click still forwards to B.
    messages.clear()
    rbtn = MouseHook(flags=0, dwExtraInfo=0)
    lbtn = MouseHook(flags=0, dwExtraInfo=0)
    assert backend.mouse_proc(0, 0x0204, ctypes.addressof(rbtn)) == 0
    assert backend.mouse_proc(0, 0x0205, ctypes.addressof(rbtn)) == 0
    assert backend.mouse_proc(0, 0x0201, ctypes.addressof(lbtn)) == 1
    assert backend.mouse_proc(0, 0x0202, ctypes.addressof(lbtn)) == 1
    drain()
    assert messages == [dict(type='button', button=1, down=True), dict(type='button', button=1, down=False)]

    # Mid-macro panic releases B (sends 'release') and clears forwarded/passthrough state.
    messages.clear()
    assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
    assert backend.key_proc(0, 0x0104, ctypes.addressof(lalt_inj)) == 1
    drain()
    engine.handle_command(dict(action='panic'))
    assert messages[-1] == dict(type='release')
    assert not backend.forwarded_keys and not backend.active_passthrough_keys


def test_windows_numlock_sync_numpad_digits_and_navigation_isolation(tmp_path, monkeypatch):
    from mouseshare.input.keymap import HID_TO_WIN
    from mouseshare.input.windows import Input, KeyHook, U, WindowsBackend

    # Real Win32 layout check: non-extended 0x45 maps to VK_NUMLOCK (0x90), whereas 0xE045 maps to 0.
    assert HID_TO_WIN[83] == 0x45
    assert U.MapVirtualKeyW(HID_TO_WIN[83], 3) == 0x90
    assert U.MapVirtualKeyW(0xE045, 3) == 0

    # Simulate realistic Win32 SendInput + GetKeyState behavior on B.
    b_locks = {0x90: False, 0x14: True, 0x91: False}
    b_sent = []
    b_outputs = []
    b_events = []

    numpad_scan_table = {
        0x52: ('0', 'NumpadIns'), 0x4F: ('1', 'NumpadEnd'), 0x50: ('2', 'NumpadDown'),
        0x51: ('3', 'NumpadPgDn'), 0x4B: ('4', 'NumpadLeft'), 0x4C: ('5', 'NumpadClear'),
        0x4D: ('6', 'NumpadRight'), 0x47: ('7', 'NumpadHome'), 0x48: ('8', 'NumpadUp'),
        0x49: ('9', 'NumpadPgUp'), 0x53: ('.', 'NumpadDel'),
    }
    ext_nav_table = {
        0x52: 'Insert', 0x47: 'Home', 0x49: 'PageUp', 0x53: 'Delete', 0x4F: 'End',
        0x51: 'PageDown', 0x4D: 'Right', 0x4B: 'Left', 0x50: 'Down', 0x48: 'Up',
    }
    operator_table = {
        (0x35, True): '/', (0x37, False): '*', (0x4A, False): '-',
        (0x4E, False): '+', (0x1C, True): 'NumEnter',
    }

    # Set up A first (so WindowsCursorShield is patched), then wire B directly to A.
    engine_a, backend_a, hook_a, raw_a, drain_a, cursor_a, messages_a = source(tmp_path / 'a', monkeypatch)
    a_locks = {'num': True, 'caps': False, 'scroll': False}
    monkeypatch.setattr(backend_a, 'lock_states', lambda: dict(a_locks))

    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'GetKeyState', lambda vk: 1 if b_locks.get(vk, False) else 0)

    engine_b = Engine(Settings(tmp_path / 'b'))
    backend_b = engine_b.backend = WindowsBackend(lambda ev: b_events.append(ev) or engine_b.enqueue(ev))
    backend_b.running = True
    monkeypatch.setattr(backend_b, 'move', lambda x, y: None)
    monkeypatch.setattr(backend_b, 'bounds', lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(backend_b, 'monitors', lambda: [dict(id='b', x=0, y=0, w=1920, h=1080, primary=True)])
    engine_b.peer_available = True

    def fake_send_input(count, pointer, size):
        assert count == 1 and size == ctypes.sizeof(Input)
        inp = ctypes.cast(pointer, ctypes.POINTER(Input)).contents
        assert inp.type == 1
        ki = inp.ki
        assert ki.wVk == 0 and ki.dwExtraInfo == MARKER
        assert ki.dwFlags & 0x0008  # KEYEVENTF_SCANCODE
        extended = bool(ki.dwFlags & 0x0001)
        down = not bool(ki.dwFlags & 0x0002)
        b_sent.append((ki.wScan, extended, down, ki.dwExtraInfo))

        # Feed the injected event back through B's own LL hook: MARKER MUST prevent re-processing/loops.
        hook_msg = 0x0100 if down else 0x0101
        hook_flags = 0x10 | (1 if extended else 0) | (0 if down else 0x80)
        hook_data = KeyHook(vkCode=0x90 if ki.wScan == 0x45 and not extended else 0,
                            scanCode=ki.wScan, flags=hook_flags, dwExtraInfo=ki.dwExtraInfo)
        assert backend_b.key_proc(0, hook_msg, ctypes.addressof(hook_data)) == 0

        if down:
            # Windows only toggles VK_NUMLOCK for non-extended 0x45 (0xE045 is dropped).
            if ki.wScan == 0x45 and not extended:
                b_locks[0x90] = not b_locks[0x90]
            elif ki.wScan == 0x3A and not extended:
                b_locks[0x14] = not b_locks[0x14]
            elif ki.wScan == 0x46 and not extended:
                b_locks[0x91] = not b_locks[0x91]
            elif not extended and ki.wScan in numpad_scan_table:
                digit, nav = numpad_scan_table[ki.wScan]
                b_outputs.append(digit if b_locks[0x90] else nav)
            elif extended and ki.wScan in ext_nav_table:
                b_outputs.append(ext_nav_table[ki.wScan])
            elif (ki.wScan, extended) in operator_table:
                b_outputs.append(operator_table[(ki.wScan, extended)])
        return 1

    monkeypatch.setattr(U, 'SendInput', fake_send_input)

    engine_a.session = SimpleNamespace(
        peer_name='B', peer_features=[],
        send=lambda msg: messages_a.append(msg) or engine_b.receive(msg) or True,
    )
    engine_b.session = SimpleNamespace(
        peer_name='A', peer_features=[],
        send=lambda msg: engine_a.receive(msg) or True,
    )

    # Configure buyer's passthrough triggers (Ins..PgDn) + macro forwarding to verify no numpad collision.
    backend_a.configure(forward_injected=True, passthrough_triggers=['Ins', 'Home', 'PgUp', 'Del', 'End', 'PgDn'])

    # Enter B: A has num=True, caps=False; B had num=False, caps=True -> B syncs both once with MARKER.
    hook_a(*cursor_a)
    raw_a(10, 0)
    drain_a()
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    assert b_locks == {0x90: True, 0x14: False, 0x91: False}
    assert b_events == []  # B's LL hook ignored its own MARKER-tagged sync injections.
    assert not backend_b.injected_keys
    assert [(s, ext, down) for s, ext, down, _ in b_sent] == [
        (0x45, False, True), (0x45, False, False),
        (0x3A, False, True), (0x3A, False, False),
    ]

    # 1. Physical Numpad 0-9, '.', '/', '*', '-', '+', Enter on A (NumLock ON) -> B gets digits & symbols.
    physical_numpad = [
        (0x60, 0x52, 0), (0x61, 0x4F, 0), (0x62, 0x50, 0), (0x63, 0x51, 0), (0x64, 0x4B, 0),
        (0x65, 0x4C, 0), (0x66, 0x4D, 0), (0x67, 0x47, 0), (0x68, 0x48, 0), (0x69, 0x49, 0),
        (0x6E, 0x53, 0), (0x6F, 0x35, 1), (0x6A, 0x37, 0), (0x6D, 0x4A, 0), (0x6B, 0x4E, 0),
        (0x0D, 0x1C, 1),
    ]
    for vk, sc, ext in physical_numpad:
        down = KeyHook(vkCode=vk, scanCode=sc, flags=ext)
        up = KeyHook(vkCode=vk, scanCode=sc, flags=ext | 0x80)
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(down)) == 1
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(up)) == 1
    drain_a()
    assert b_outputs == ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '.', '/', '*', '-', '+', 'NumEnter']

    # 2. Macro-injected VK_NUMPAD0..9 / VK_DECIMAL / operators with scanCode=0 (even with stray EXT flag)
    #    STILL forward as numpad digits/operators and never collide with navigation keys.
    b_outputs.clear()
    for vk, ext in [(0x60, 0), (0x61, 1), (0x65, 0), (0x69, 1), (0x6E, 1), (0x6F, 0), (0x6A, 0), (0x6D, 0), (0x6B, 0)]:
        down = KeyHook(vkCode=vk, scanCode=0, flags=0x10 | ext)
        up = KeyHook(vkCode=vk, scanCode=0, flags=0x90 | ext)
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(down)) == 1
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(up)) == 1
    drain_a()
    assert b_outputs == ['0', '1', '5', '9', '.', '/', '*', '-', '+']

    # 3. Dedicated navigation keys: physical Ins..PgDn pass through (buyer trigger), arrows forward to B,
    #    and when passthrough is cleared all 10 dedicated nav keys forward cleanly regardless of NumLock.
    b_outputs.clear()
    for vk, sc in [(0x2D, 0x52), (0x24, 0x47), (0x21, 0x49), (0x2E, 0x53), (0x23, 0x4F), (0x22, 0x51)]:
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=1))) == 0
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=0x81))) == 0
    drain_a()
    assert b_outputs == []

    backend_a.configure(forward_injected=True, passthrough_triggers=[])
    for vk, sc in [
        (0x2D, 0x52), (0x24, 0x47), (0x21, 0x49), (0x2E, 0x53), (0x23, 0x4F),
        (0x22, 0x51), (0x27, 0x4D), (0x25, 0x4B), (0x28, 0x50), (0x26, 0x48),
    ]:
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=1))) == 1
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=0x81))) == 1
    drain_a()
    assert b_outputs == ['Insert', 'Home', 'PageUp', 'Delete', 'End', 'PageDown', 'Right', 'Left', 'Down', 'Up']

    # Macro-injected nav keys with scanCode=0 and no EXT flag still map to dedicated nav, not numpad digits.
    b_outputs.clear()
    for vk in (0x24, 0x25, 0x2D):
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(KeyHook(vkCode=vk, scanCode=0, flags=0x10))) == 1
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(KeyHook(vkCode=vk, scanCode=0, flags=0x90))) == 1
    drain_a()
    assert b_outputs == ['Home', 'Left', 'Insert']

    # 4. Press physical NumLock on A while controlling B -> B toggles NumLock OFF (via non-extended 0x45).
    b_outputs.clear()
    assert backend_a.key_proc(0, 0x0100, ctypes.addressof(KeyHook(vkCode=0x90, scanCode=0x45, flags=1))) == 1
    assert backend_a.key_proc(0, 0x0101, ctypes.addressof(KeyHook(vkCode=0x90, scanCode=0x45, flags=0x81))) == 1
    drain_a()
    assert b_locks[0x90] is False
    assert a_locks['num'] is True  # A's local NumLock stays untouched while captured.

    # With B's NumLock OFF, physical numpad digits (vk=VK_INSERT..VK_DELETE, scan!=0, ext=0) map to numpad nav,
    # while operators & dedicated nav keys still work normally.
    for vk, sc, ext in [(0x2D, 0x52, 0), (0x23, 0x4F, 0), (0x0C, 0x4C, 0), (0x2E, 0x53, 0), (0x6B, 0x4E, 0), (0x24, 0x47, 1)]:
        assert backend_a.key_proc(0, 0x0100, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=ext))) == 1
        assert backend_a.key_proc(0, 0x0101, ctypes.addressof(KeyHook(vkCode=vk, scanCode=sc, flags=ext | 0x80))) == 1
    drain_a()
    assert b_outputs == ['NumpadIns', 'NumpadEnd', 'NumpadClear', 'NumpadDel', '+', 'Home']

    # 5. Return to A: A's lock states remain untouched, and re-entering B syncs B back to A's NumLock=True.
    engine_b.send(dict(type='return', position=0.5))
    assert engine_a.state == 'local' and engine_b.state == 'local'
    assert a_locks == {'num': True, 'caps': False, 'scroll': False}
    b_sent.clear()
    cursor_a[:] = [1919, 500]
    hook_a(*cursor_a)
    raw_a(10, 0)
    drain_a()
    assert b_locks[0x90] is True
    assert [(s, ext, down) for s, ext, down, _ in b_sent] == [(0x45, False, True), (0x45, False, False)]


def test_windows_capture_switches_foreground_to_hidden_window_and_restores_on_return(tmp_path, monkeypatch):
    from mouseshare.input.windows import (
        MNC_CLOSE, SC_KEYMENU, SW_SHOW, U, WM_MENUCHAR, WM_SYSCOMMAND,
    )

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    game_hwnd = 0x1001
    capture_hwnd = 0x2002
    backend.capture_window = capture_hwnd
    backend.thread_id = 0  # Execute synchronously on current thread in unit test.

    state = {'fg': game_hwnd, 'shown': False, 'attach_log': [], 'first_set_fg_rejected': True}
    monkeypatch.setattr(U, 'GetForegroundWindow', lambda: state['fg'])
    monkeypatch.setattr(U, 'GetWindowThreadProcessId', lambda hwnd, pid_ptr=None: 777 if hwnd == game_hwnd else 888)
    monkeypatch.setattr(U, 'ShowWindow', lambda hwnd, cmd: state.update(shown=(cmd == SW_SHOW)) or 1)
    monkeypatch.setattr(U, 'IsWindow', lambda hwnd: hwnd in (game_hwnd, capture_hwnd))
    monkeypatch.setattr(U, 'IsWindowVisible', lambda hwnd: hwnd == game_hwnd)
    monkeypatch.setattr(U, 'BringWindowToTop', lambda hwnd: 1)
    monkeypatch.setattr(U, 'SetActiveWindow', lambda hwnd: hwnd)
    monkeypatch.setattr(U, 'SetFocus', lambda hwnd: hwnd)

    def fake_attach(a, b, flag):
        state['attach_log'].append((a, b, bool(flag)))
        return 1

    def fake_set_fg(hwnd):
        # First direct SetForegroundWindow fails (simulating Windows foreground lock timeout);
        # second attempt (under AttachThreadInput) succeeds.
        if hwnd == capture_hwnd and state['first_set_fg_rejected']:
            state['first_set_fg_rejected'] = False
            return 0
        state['fg'] = hwnd
        return 1

    monkeypatch.setattr(U, 'AttachThreadInput', fake_attach)
    monkeypatch.setattr(U, 'SetForegroundWindow', fake_set_fg)
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: 0)

    # Cross from A's game to B -> capture_window takes foreground via AttachThreadInput fallback.
    hook(*cursor)
    raw(10, 0)
    drain()
    assert backend.captured and state['shown'] is True
    assert state['fg'] == capture_hwnd
    assert backend.focus_switches == 1
    assert any(flag is True for _, _, flag in state['attach_log'])
    assert state['attach_log'][-1][2] is False  # Always detached cleanly!

    # Capture window itself ignores foreground game checks and suppresses Alt system menu / beep.
    assert backend.foreground() == ("", False)
    assert backend.window_proc(capture_hwnd, WM_SYSCOMMAND, SC_KEYMENU, 0) == 0
    assert backend.window_proc(capture_hwnd, WM_MENUCHAR, 0, 0) == (MNC_CLOSE << 16)

    # Return to A -> capture_window hides and restores previous game foreground window.
    engine.receive(dict(type='return', position=0.5))
    assert not backend.captured and state['shown'] is False
    assert state['fg'] == game_hwnd

    # If user already focused a different window (0x3003) before uncapture, do NOT steal focus back.
    backend.capture(True)
    assert state['fg'] == capture_hwnd
    state['fg'] = 0x3003
    backend.capture(False)
    assert state['fg'] == 0x3003


def test_windows_reconcile_physical_active_modifiers_and_llkhf_altdown_resync(tmp_path, monkeypatch):
    from mouseshare.input.windows import KeyHook, U

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    held_vks = set()
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: -32768 if vk in held_vks else 0)

    # 1. Stale LAlt (226) and left button (1) in backend state are recovered by reconcile_physical(),
    #    while an actually held LShift (225 -> VK_LSHIFT 0xA0) is preserved.
    backend.keys.update({225, 226})
    backend.buttons.add(1)
    held_vks.add(0xA0)  # VK_LSHIFT physically down
    backend.reconcile_physical()
    assert backend.keys == {225}
    assert not backend.buttons
    assert backend.recovered_releases == 2

    # 2. active_modifiers() reflects live GetAsyncKeyState for all 8 modifier keys.
    held_vks.clear()
    held_vks.add(0xA4)  # VK_LMENU (LAlt)
    assert backend.active_modifiers() == [226]
    assert backend.keys == {226}

    # 3. LLKHF_ALTDOWN (0x20) fallback: if captured and E arrives with LLKHF_ALTDOWN set
    #    while MouseShare missed the prior Alt keydown, key_proc synthesizes LAlt down first!
    held_vks.clear()
    backend.keys.clear()
    hook(*cursor)
    raw(10, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()

    e_with_alt = KeyHook(vkCode=0x45, scanCode=0x12, flags=0x20, dwExtraInfo=0)
    e_up = KeyHook(vkCode=0x45, scanCode=0x12, flags=0x80, dwExtraInfo=0)
    alt_up = KeyHook(vkCode=0xA4, scanCode=0x38, flags=0x80, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(e_with_alt)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(e_up)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(alt_up)) == 1
    drain()
    assert backend.alt_resyncs == 1
    assert messages == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=8, down=True),
        dict(type='key', key=8, down=False),
        dict(type='key', key=226, down=False),
    ]


def test_windows_foreground_elevated_detection(tmp_path, monkeypatch):
    import mouseshare.input.windows as native
    from mouseshare.input.windows import U

    engine, backend, *_ = source(tmp_path, monkeypatch)
    backend._elevated = False
    backend.capture_window = 0x2002

    current = {'hwnd': 0x4444, 'cls': 'GameWindow', 'pid': 5555}
    monkeypatch.setattr(U, 'GetForegroundWindow', lambda: current['hwnd'])

    def fake_class(hwnd, buf, size):
        buf.value = current['cls']
        return len(current['cls'])

    def fake_pid(hwnd, pid_ptr):
        if pid_ptr:
            ctypes.cast(pid_ptr, ctypes.POINTER(native.W.DWORD)).contents.value = current['pid']
        return 1

    monkeypatch.setattr(U, 'GetClassNameW', fake_class)
    monkeypatch.setattr(U, 'GetWindowThreadProcessId', fake_pid)
    monkeypatch.setattr(native, 'is_pid_elevated', lambda pid, self_elevated=None: pid == 5555)
    monkeypatch.setattr(backend, '_exe_for_pid', lambda pid: 'mhmain.exe')

    # Unelevated MouseShare + elevated game foreground -> detected!
    assert backend.foreground_elevated() == (True, 'mhmain.exe')

    # Desktop shell window -> ignored
    current['cls'] = 'Progman'
    assert backend.foreground_elevated() == (False, '')

    # Own capture window -> ignored
    current['cls'] = 'MouseShareRawInput'
    current['hwnd'] = 0x2002
    assert backend.foreground_elevated() == (False, '')

    # Elevated MouseShare -> never warns
    current['hwnd'] = 0x4444
    current['cls'] = 'GameWindow'
    backend._elevated = True
    assert backend.foreground_elevated() == (False, '')


def test_windows_lwin_ralt_altgr_and_special_modifier_passthrough(tmp_path, monkeypatch):
    from mouseshare.input.windows import KeyHook, U

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'MapVirtualKeyW', lambda vk, mode: {0x51: 0x10, 0x31: 0x02}.get(vk, 0))
    held_vks = set()
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: -32768 if vk in held_vks else 0)

    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()

    backend.configure(
        forward_injected=True,
        passthrough_triggers=['LWin', 'RAlt', 'RWin', 'Menu', 'RCtrl', 'LShift', 'RShift'],
    )

    # 1. Physical LWin down/up (even without LLKHF_EXTENDED) passes through; macro releases/restores
    #    LWin + injects vkE8 menu mask key + sends Q -> B receives ONLY Q, zero stuck LWin!
    lwin_phys_down = KeyHook(vkCode=0x5B, scanCode=0x5B, flags=0x00, dwExtraInfo=0)
    lwin_inj_up = KeyHook(vkCode=0x5B, scanCode=0, flags=0x90, dwExtraInfo=0)
    mask_down = KeyHook(vkCode=0xE8, scanCode=0, flags=0x10, dwExtraInfo=0)
    mask_up = KeyHook(vkCode=0xE8, scanCode=0, flags=0x90, dwExtraInfo=0)
    q_inj_down = KeyHook(vkCode=0x51, scanCode=0, flags=0x10, dwExtraInfo=0)
    q_inj_up = KeyHook(vkCode=0x51, scanCode=0, flags=0x90, dwExtraInfo=0)
    lwin_inj_down = KeyHook(vkCode=0x5B, scanCode=0, flags=0x10, dwExtraInfo=0)
    lwin_phys_up = KeyHook(vkCode=0x5B, scanCode=0x5B, flags=0x81, dwExtraInfo=0)

    assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_phys_down)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_inj_up)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(mask_down)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(mask_up)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(q_inj_down)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(q_inj_up)) == 1
    assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_inj_down)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_phys_up)) == 0
    drain()
    assert messages == [
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
    ]
    assert not backend.keys and not backend.forwarded_keys and not backend.active_passthrough_keys

    # 2. Physical RAlt on AltGr layout: synthetic fake LCtrl (scanCode 0x21D) + VK_RMENU pass through
    #    on press, key-repeat, and release; fake LCtrl NEVER leaks to B or pollutes backend.keys!
    messages.clear()
    fake_lctrl_down = KeyHook(vkCode=0xA2, scanCode=0x21D, flags=0x00, dwExtraInfo=0)
    fake_lctrl_up = KeyHook(vkCode=0xA2, scanCode=0x21D, flags=0x80, dwExtraInfo=0)
    ralt_down = KeyHook(vkCode=0xA5, scanCode=0x38, flags=0x21, dwExtraInfo=0)
    ralt_up = KeyHook(vkCode=0xA5, scanCode=0x38, flags=0x81, dwExtraInfo=0)
    lctrl_inj_up = KeyHook(vkCode=0xA2, scanCode=0, flags=0x90, dwExtraInfo=0)
    lctrl_inj_down = KeyHook(vkCode=0xA2, scanCode=0, flags=0x10, dwExtraInfo=0)
    ralt_inj_up = KeyHook(vkCode=0xA5, scanCode=0, flags=0x90, dwExtraInfo=0)
    ralt_inj_down = KeyHook(vkCode=0xA5, scanCode=0, flags=0x10, dwExtraInfo=0)
    lalt_inj_down = KeyHook(vkCode=0xA4, scanCode=0x38, flags=0x11, dwExtraInfo=0)  # stray EXT stays LAlt
    lalt_inj_up = KeyHook(vkCode=0xA4, scanCode=0x38, flags=0x91, dwExtraInfo=0)

    assert backend.key_proc(0, 0x0100, ctypes.addressof(fake_lctrl_down)) == 0
    assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
    assert not backend.keys and backend._altgr_passthrough_ctrl is True
    # Key repeat while held
    assert backend.key_proc(0, 0x0100, ctypes.addressof(fake_lctrl_down)) == 0
    assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
    # Macro temporarily releases AltGr (LCtrl+RAlt), injects LAlt+Q, restores AltGr
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lctrl_inj_up)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_inj_up)) == 0
    assert backend.key_proc(0, 0x0104, ctypes.addressof(lalt_inj_down)) == 1
    assert backend.key_proc(0, 0x0104, ctypes.addressof(q_inj_down)) == 1
    assert backend.key_proc(0, 0x0105, ctypes.addressof(q_inj_up)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lalt_inj_up)) == 1
    assert backend.key_proc(0, 0x0100, ctypes.addressof(lctrl_inj_down)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(ralt_inj_down)) == 0
    # Release AltGr
    assert backend.key_proc(0, 0x0101, ctypes.addressof(fake_lctrl_up)) == 0
    assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 0
    drain()
    assert messages == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
    ]
    assert not backend.keys and not backend.forwarded_keys and not backend._altgr_passthrough_ctrl

    # 3. Other special keys (RWin, Menu, RCtrl, LShift, RShift with LLKHF_EXTENDED) all pass through cleanly.
    messages.clear()
    for vk, scan, flags in (
        (0x5C, 0x5C, 0x01),  # RWin
        (0x5D, 0x5D, 0x01),  # Menu
        (0xA3, 0x11D, 0x00), # RCtrl with high-byte scan
        (0xA0, 0x2A, 0x00),  # LShift
        (0xA1, 0x36, 0x01),  # RShift with LLKHF_EXTENDED
    ):
        kd = KeyHook(vkCode=vk, scanCode=scan, flags=flags, dwExtraInfo=0)
        ku = KeyHook(vkCode=vk, scanCode=scan, flags=flags | 0x80, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(kd)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ku)) == 0
    drain()
    assert messages == [] and not backend.keys and not backend.active_passthrough_keys

    # 4. LLKHF_ALTDOWN resync and active_modifiers() never leak passthrough RAlt/LWin onto B.
    held_vks.update({0x5B, 0xA5})
    assert backend.active_modifiers() == []
    assert not backend.keys
    e_with_alt = KeyHook(vkCode=0x45, scanCode=0x12, flags=0x20, dwExtraInfo=0)
    e_up = KeyHook(vkCode=0x45, scanCode=0x12, flags=0x80, dwExtraInfo=0)
    assert backend.key_proc(0, 0x0104, ctypes.addressof(e_with_alt)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(e_up)) == 1
    drain()
    assert messages == [dict(type='key', key=8, down=True), dict(type='key', key=8, down=False)]

    # 5. Default-off (forward_injected=False) preserves exact original behavior:
    #    LWin/RAlt/AltGr fake LCtrl forward normally and injected keys are ignored.
    messages.clear()
    backend.configure(forward_injected=False, passthrough_triggers=['LWin', 'RAlt'])
    assert backend.active_modifiers() == [227, 230]
    backend.keys.clear()
    held_vks.clear()
    assert backend.key_proc(0, 0x0100, ctypes.addressof(q_inj_down)) == 0
    assert backend.key_proc(0, 0x0100, ctypes.addressof(fake_lctrl_down)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(fake_lctrl_up)) == 1
    assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_phys_down)) == 1
    assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_phys_up)) == 1
    drain()
    assert messages == [
        dict(type='key', key=224, down=True),
        dict(type='key', key=224, down=False),
        dict(type='key', key=227, down=True),
        dict(type='key', key=227, down=False),
    ]


def test_windows_ahk_default_ctrl_mask_generic_vk_intentional_combo_altgr_route_and_diag_log(tmp_path, monkeypatch):
    import json
    from mouseshare.input.windows import KeyHook, U
    from mouseshare.macro_log import macro_log

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'MapVirtualKeyW', lambda vk, mode: {0x51: 0x10, 0x52: 0x13, 0x43: 0x2E}.get(vk, 0))
    held_vks = set()
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: -32768 if vk in held_vks else 0)

    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()

    try:
        engine.settings.set(
            forward_injected=True,
            passthrough_triggers=['LWin', 'RAlt', 'RShift'],
            macro_diagnostics=True,
        )
        engine.sync_backend_settings()

        # 1. AHK default MenuMaskKey (vk11/sc1D Ctrl) on LWin trigger:
        #    BOTH Ctrl mask events return 0 (delivered to local A to suppress Start menu) while Q forwards,
        #    LWin restore is suppressed, and zero keys stay stuck on B.
        lwin_down = KeyHook(vkCode=0x5B, scanCode=0x5B, flags=0x01, dwExtraInfo=0)
        lwin_up = KeyHook(vkCode=0x5B, scanCode=0x5B, flags=0x81, dwExtraInfo=0)
        ctrl_mask_down = KeyHook(vkCode=0x11, scanCode=0x1D, flags=0x10, dwExtraInfo=0)
        ctrl_mask_up = KeyHook(vkCode=0x11, scanCode=0x1D, flags=0x90, dwExtraInfo=0)
        lwin_inj_up = KeyHook(vkCode=0x5B, scanCode=0, flags=0x90, dwExtraInfo=0)
        lwin_inj_down = KeyHook(vkCode=0x5B, scanCode=0, flags=0x10, dwExtraInfo=0)
        q_inj_down = KeyHook(vkCode=0x51, scanCode=0, flags=0x10, dwExtraInfo=0)
        q_inj_up = KeyHook(vkCode=0x51, scanCode=0, flags=0x90, dwExtraInfo=0)

        assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_down)) == 0
        assert backend.key_proc(0, 0x0100, ctypes.addressof(ctrl_mask_down)) == 0  # reaches A too!
        assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_inj_up)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ctrl_mask_up)) == 0    # reaches A too!
        assert backend.key_proc(0, 0x0100, ctypes.addressof(q_inj_down)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(q_inj_up)) == 1
        assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_inj_down)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_up)) == 0
        # Post-release vkE8 mask (Issue #4) also passes locally even though active_passthrough_keys is empty!
        mask_e8_down = KeyHook(vkCode=0xE8, scanCode=0, flags=0x10, dwExtraInfo=0)
        mask_e8_up = KeyHook(vkCode=0xE8, scanCode=0, flags=0x90, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(mask_e8_down)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(mask_e8_up)) == 0
        drain()
        assert messages == [
            dict(type='key', key=224, down=True),
            dict(type='key', key=224, down=False),
            dict(type='key', key=20, down=True),
            dict(type='key', key=20, down=False),
        ]
        assert not backend.forwarded_keys and not backend.active_passthrough_keys

        # 2. Intentional Win+R after releasing LWin (Issue #3): B receives full Win+R, not just R!
        messages.clear()
        r_inj_down = KeyHook(vkCode=0x52, scanCode=0, flags=0x10, dwExtraInfo=0)
        r_inj_up = KeyHook(vkCode=0x52, scanCode=0, flags=0x90, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_down)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_inj_up)) == 0
        assert backend.key_proc(0, 0x0100, ctypes.addressof(lwin_inj_down)) == 1
        assert backend.key_proc(0, 0x0100, ctypes.addressof(r_inj_down)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(r_inj_up)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_inj_up)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(lwin_up)) == 0
        drain()
        assert messages == [
            dict(type='key', key=227, down=True),
            dict(type='key', key=21, down=True),
            dict(type='key', key=21, down=False),
            dict(type='key', key=227, down=False),
        ]
        assert not backend.forwarded_keys

        # 3. Generic VK_MENU release/restore on US layout RAlt trigger (Issue #2): zero stuck LAlt on B!
        messages.clear()
        ralt_down = KeyHook(vkCode=0xA5, scanCode=0x38, flags=0x21, dwExtraInfo=0)
        ralt_up = KeyHook(vkCode=0xA5, scanCode=0x38, flags=0x81, dwExtraInfo=0)
        vk_menu_up = KeyHook(vkCode=0x12, scanCode=0x38, flags=0x90, dwExtraInfo=0)
        vk_menu_down = KeyHook(vkCode=0x12, scanCode=0x38, flags=0x10, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(vk_menu_up)) == 0
        assert backend.key_proc(0, 0x0100, ctypes.addressof(q_inj_down)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(q_inj_up)) == 1
        assert backend.key_proc(0, 0x0104, ctypes.addressof(vk_menu_down)) == 1  # LAlt never held on A
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 0
        drain()
        assert messages == [
            dict(type='key', key=20, down=True),
            dict(type='key', key=20, down=False),
        ]
        assert not backend.forwarded_keys

        # 4. AltGr held during active_modifiers() (Issue #5): fake LCtrl (224) is skipped & never pollutes keys!
        messages.clear()
        fake_lctrl_down = KeyHook(vkCode=0xA2, scanCode=0x21D, flags=0x00, dwExtraInfo=0)
        fake_lctrl_up = KeyHook(vkCode=0xA2, scanCode=0x21D, flags=0x80, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(fake_lctrl_down)) == 0
        assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
        held_vks.update({0xA2, 0xA5})
        assert backend.active_modifiers() == []
        assert not backend.keys
        assert backend.key_proc(0, 0x0101, ctypes.addressof(fake_lctrl_up)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 0
        held_vks.clear()
        assert not backend.keys and not backend._altgr_passthrough_ctrl

        # 5. Real LCtrl + passthrough RAlt with feature ON: real LCtrl stays cleanly tracked on B!
        messages.clear()
        real_lctrl_down = KeyHook(vkCode=0xA2, scanCode=0x1D, flags=0x00, dwExtraInfo=0)
        real_lctrl_up = KeyHook(vkCode=0xA2, scanCode=0x1D, flags=0x80, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(real_lctrl_down)) == 1
        assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 0
        assert backend.key_proc(0, 0x0101, ctypes.addressof(real_lctrl_up)) == 1
        drain()
        assert messages == [
            dict(type='key', key=224, down=True),
            dict(type='key', key=224, down=False),
        ]
        assert not backend.keys

        # 6. Feature ON with RAlt NOT a trigger: AltGr behaves identically to main (forwards cleanly).
        messages.clear()
        backend.configure(forward_injected=True, passthrough_triggers=['LWin'], macro_diagnostics=True)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(fake_lctrl_down)) == 1
        assert backend.key_proc(0, 0x0104, ctypes.addressof(ralt_down)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(fake_lctrl_up)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(ralt_up)) == 1
        drain()
        assert messages == [
            dict(type='key', key=224, down=True),
            dict(type='key', key=230, down=True),
            dict(type='key', key=224, down=False),
            dict(type='key', key=230, down=False),
        ]
        assert not backend.keys

        # 7. Diagnostic log keeps trigger/modifier vk/scan/flags; character keys are anonymous, typing absent.
        normal_a_down = KeyHook(vkCode=0x41, scanCode=0x1E, flags=0x00, dwExtraInfo=0)
        normal_a_up = KeyHook(vkCode=0x41, scanCode=0x1E, flags=0x80, dwExtraInfo=0)
        assert backend.key_proc(0, 0x0100, ctypes.addressof(normal_a_down)) == 1
        assert backend.key_proc(0, 0x0101, ctypes.addressof(normal_a_up)) == 1
        macro_log.flush()
        log_file = tmp_path / 'macro-diagnostics.log'
        assert log_file.exists()
        rows = [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines()]
        assert any(r.get('vk') == '0x5B' and r.get('action') == 'passthrough' for r in rows)
        assert any(r.get('vk') == '0x11' and r.get('action') == 'dual_delivered_ctrl' for r in rows)
        assert any(r.get('action') == 'forwarded_injected' and r.get('kind') == 'other'
                   and 'vk' not in r and 'scan' not in r for r in rows)
        assert not any(r.get('vk') in ('0x51', '0x41') for r in rows)
    finally:
        macro_log.configure(False)


def test_windows_macro_modifiers_follow_event_order_not_timers(tmp_path, monkeypatch):
    import json
    import time

    from mouseshare.input.windows import KeyHook, U
    from mouseshare.macro_log import macro_log

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'MapVirtualKeyW', lambda vk, mode: {
        0x51: 0x10, 0x52: 0x13, 0x44: 0x20, 0x09: 0x0F, 0x50: 0x19}.get(vk, 0))
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: 0)
    clock = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])

    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()
    backend.configure(forward_injected=True, passthrough_triggers=['LWin', 'RAlt'])
    INJ, EXT = 0x10, 0x01

    def key(vk, scan, flags, down, after=0.0):
        clock[0] += after
        value = KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80), dwExtraInfo=0)
        return backend.key_proc(0, 0x0100 if down else 0x0101, ctypes.addressof(value))

    def sent():
        drain()
        out = [(m['key'], m['down']) for m in messages if m.get('type') == 'key']
        messages.clear()
        return out

    def lwin(flags, down, after=0.0):
        return key(0x5B, 0x5B, flags | EXT, down, after)

    def tap(vk, scan, flags=INJ):
        return key(vk, scan, flags, True), key(vk, scan, flags, False)

    # 1. Long macro: releases LWin, types Q, the user lets go, then the macro sends Win+D.
    #    Whatever the gap (0.01 s ... 5 s), B gets Win+D and A is left with nothing held.
    for gap in (0.01, 0.2, 0.8, 5.0):
        assert lwin(0, True) == 0
        assert lwin(INJ, False) == 0
        assert tap(0x51, 0x10) == (1, 1)
        assert lwin(0, False, after=0.05) == 0
        assert lwin(INJ, True, after=gap) == 1
        assert tap(0x44, 0x20) == (1, 1)
        assert lwin(INJ, False) == 1
        assert sent() == [(20, True), (20, False), (227, True), (7, True), (7, False), (227, False)]
        assert not backend.forwarded_keys

    # 2. Blind restore after the physical release goes nowhere (any delay); the next physical
    #    press ends the wait, so a later payload never inherits Win.
    for gap in (0.01, 0.2, 5.0):
        assert lwin(0, True) == 0
        assert lwin(INJ, False) == 0
        assert tap(0x51, 0x10) == (1, 1)
        assert lwin(0, False, after=0.05) == 0
        assert lwin(INJ, True, after=gap) == 1
        assert tap(0x52, 0x13, 0) == (1, 1)
        assert tap(0x51, 0x10) == (1, 1)
        assert sent() == [(20, True), (20, False), (21, True), (21, False), (20, True), (20, False)]
        assert not backend.forwarded_keys and not backend.deferred_downs

    # 3. Release, intentional Win+R, then restore: no trailing lone Win tap on B.
    assert lwin(0, True) == 0
    assert lwin(INJ, False) == 0
    assert lwin(INJ, True) == 1
    assert tap(0x52, 0x13) == (1, 1)
    assert lwin(INJ, False) == 1
    assert lwin(INJ, True) == 0
    assert lwin(0, False) == 0
    assert sent() == [(227, True), (21, True), (21, False), (227, False)]

    # 4. Release, payload, Win+D, restore while held: B gets Q then Win+D; A keeps only the held key.
    assert lwin(0, True) == 0
    assert lwin(INJ, False) == 0
    assert tap(0x51, 0x10) == (1, 1)
    assert lwin(INJ, True) == 0
    assert tap(0x44, 0x20) == (1, 1)
    assert lwin(INJ, False) == 1
    assert lwin(INJ, True) == 0
    assert lwin(0, False) == 0
    assert sent() == [(20, True), (20, False), (227, True), (7, True), (7, False), (227, False)]
    assert not backend.forwarded_keys and not backend.mirrored_keys

    # 5. RAlt trigger: release, payload, LAlt+Tab, restore -> exact LAlt+Tab on B; LAlt never on A.
    assert key(0xA5, 0x38, EXT | 0x20, True) == 0
    assert key(0xA5, 0x38, INJ | EXT, False) == 0
    assert tap(0x51, 0x10) == (1, 1)
    assert key(0xA4, 0x38, INJ, True) == 1
    assert tap(0x09, 0x0F, INJ | 0x20) == (1, 1)
    assert key(0xA4, 0x38, INJ, False) == 1
    assert key(0xA5, 0x38, INJ | EXT, True) == 0
    assert key(0xA5, 0x38, EXT, False) == 0
    assert sent() == [(20, True), (20, False), (226, True), (43, True), (43, False), (226, False)]

    # 5b. G-Mouse style generic keybd_event (scanCode 0): RAlt held, VK_MENU/VK_CONTROL/VK_SHIFT
    #     released, payload, VK_MENU restored -> B gets only Q; nothing stays held on either side.
    assert key(0xA5, 0x38, EXT | 0x20, True) == 0
    assert key(0x12, 0, INJ, False) == 0
    assert key(0x11, 0, INJ, False) == 1
    assert key(0x10, 0, INJ, False) == 1
    assert tap(0x51, 0x10) == (1, 1)
    assert key(0x12, 0, INJ, True) == 1
    assert key(0xA5, 0x38, EXT, False) == 0
    assert sent() == [(224, False), (225, False), (20, True), (20, False)]
    assert not backend.forwarded_keys and not backend.pending_restores

    # 6. AHK's Ctrl mask right after the Win release reaches A as well, regardless of delay;
    #    any other key in between closes that window and Ctrl goes to B only.
    assert lwin(0, True) == 0
    assert lwin(0, False) == 0
    assert key(0x11, 0x1D, INJ, True, after=5.0) == 0
    assert key(0x11, 0x1D, INJ, False) == 0
    assert lwin(0, True) == 0
    assert lwin(0, False) == 0
    assert tap(0x52, 0x13, 0) == (1, 1)
    assert tap(0x11, 0x1D) == (1, 1)
    assert sent() == [(224, True), (224, False), (21, True), (21, False), (224, True), (224, False)]

    # 7. KEYEVENTF_UNICODE text (VK_PACKET, scanCode = UTF-16 unit) never becomes a key on B.
    for ch in '东中文A1':
        assert tap(0xE7, ord(ch)) == (1, 1)
    assert sent() == []

    # 8. Diagnostics: only while sharing with forwarding on; trigger/modifiers keep vk/scan,
    #    character keys and text are anonymous; nothing is recorded once back on this computer.
    try:
        engine.settings.set(forward_injected=True, passthrough_triggers=['LWin', 'RAlt'], macro_diagnostics=True)
        engine.sync_backend_settings()
        assert lwin(0, True) == 0
        assert lwin(INJ, False) == 0
        assert tap(0x51, 0x10) == (1, 1)
        assert tap(0xE7, ord('密')) == (1, 1)
        assert lwin(INJ, True) == 0
        assert lwin(0, False) == 0
        assert tap(0x41, 0x1E, 0) == (1, 1)
        engine.release(True)
        assert not backend.captured
        assert tap(0xE7, ord('p')) == (0, 0)
        assert tap(0x50, 0x19) == (0, 0)
        macro_log.flush()
        rows = [json.loads(line) for line in (tmp_path / 'macro-diagnostics.log').read_text(
            encoding='utf-8').splitlines()]
        keys = [r for r in rows if r.get('event') == 'key']
        assert any(r.get('vk') == '0x5B' and r.get('injected') for r in keys)
        assert [r for r in keys if r.get('kind') == 'other']
        for r in keys:
            if r.get('kind') == 'other':
                assert 'vk' not in r and 'scan' not in r and 'key' not in r
            else:
                assert r['key'] in range(224, 232) or r['key'] in backend.passthrough_keys
        assert len(keys) == 8  # LWin x4, Q x2, VK_PACKET x2; physical A and post-release input absent
        text = json.dumps(rows, ensure_ascii=False)
        assert '0x5BC6' not in text and '密' not in text and '0x51' not in text and '0x41' not in text
    finally:
        macro_log.configure(False)


def _ctrl_mask_source(tmp_path, monkeypatch):
    from mouseshare.input.windows import KeyHook, MouseHook, U

    engine, backend, hook, raw, drain, cursor, messages = source(tmp_path, monkeypatch)
    monkeypatch.setattr(U, 'CallNextHookEx', lambda *args: 0)
    monkeypatch.setattr(U, 'MapVirtualKeyW', lambda vk, mode: {0x51: 0x10}.get(vk, 0))
    monkeypatch.setattr(U, 'GetAsyncKeyState', lambda vk: 0)
    hook(*cursor)
    raw(8, 0)
    drain()
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending' and backend.captured
    messages.clear()
    backend.configure(forward_injected=True, passthrough_triggers=['LWin', 'RAlt'])

    def key(vk, scan, flags, down):
        value = KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80), dwExtraInfo=0)
        return backend.key_proc(0, 0x0100 if down else 0x0101, ctypes.addressof(value))

    def click(flags=0):
        down, up = MouseHook(flags=flags, dwExtraInfo=0), MouseHook(flags=flags, dwExtraInfo=0)
        return (backend.mouse_proc(0, 0x0201, ctypes.addressof(down)),
                backend.mouse_proc(0, 0x0202, ctypes.addressof(up)))

    def sent():
        drain()
        out = [(m['key'], m['down']) for m in messages if m.get('type') == 'key']
        messages.clear()
        return out

    return backend, key, click, sent


def test_windows_ctrl_mask_release_reaches_a_while_physical_rctrl_is_down(tmp_path, monkeypatch):
    backend, key, click, sent = _ctrl_mask_source(tmp_path, monkeypatch)
    INJ, EXT = 0x10, 0x01
    # 1. LWin held, AHK Ctrl mask reaches A; the user presses physical RCtrl meanwhile. The mask's
    #    release must still reach A, or A keeps LCtrl down.
    assert key(0x5B, 0x5B, EXT, True) == 0
    assert key(0x11, 0x1D, INJ, True) == 0
    assert key(0xA3, 0x1D, EXT, True) == 1
    assert key(0x11, 0x1D, INJ, False) == 0
    assert key(0xA3, 0x1D, EXT, False) == 1
    assert key(0x5B, 0x5B, EXT, False) == 0
    assert not backend._dual_delivered_ctrl
    assert sent() == [(224, True), (228, True), (224, False), (228, False)]

    # 2. Same for the mask sent right after the Win release.
    assert key(0x5B, 0x5B, EXT, True) == 0
    assert key(0x5B, 0x5B, EXT, False) == 0
    assert key(0x11, 0x1D, INJ, True) == 0
    assert key(0xA3, 0x1D, EXT, True) == 1
    assert key(0x11, 0x1D, INJ, False) == 0
    assert key(0xA3, 0x1D, EXT, False) == 1
    assert not backend._dual_delivered_ctrl
    assert sent() == [(224, True), (228, True), (224, False), (228, False)]


def test_windows_mouse_click_closes_ctrl_mask_window(tmp_path, monkeypatch):
    backend, key, click, sent = _ctrl_mask_source(tmp_path, monkeypatch)
    INJ, EXT = 0x10, 0x01
    # 1. A physical click after the Win release closes the mask window: a later Ctrl goes to B only.
    assert key(0x5B, 0x5B, EXT, True) == 0
    assert key(0x5B, 0x5B, EXT, False) == 0
    assert click() == (1, 1)
    assert key(0x11, 0x1D, INJ, True) == 1
    assert key(0x11, 0x1D, INJ, False) == 1
    assert sent() == [(224, True), (224, False)]

    # 2. So does an injected click (a macro's mouse payload).
    assert key(0x5B, 0x5B, EXT, True) == 0
    assert key(0x5B, 0x5B, EXT, False) == 0
    assert click(flags=1) == (1, 1)
    assert key(0x11, 0x1D, INJ, True) == 1
    assert key(0x11, 0x1D, INJ, False) == 1
    assert sent() == [(224, True), (224, False)]
    assert not backend.forwarded_keys and not backend._dual_delivered_ctrl

    # 3. Without the click, the mask still reaches A.
    assert key(0x5B, 0x5B, EXT, True) == 0
    assert key(0x5B, 0x5B, EXT, False) == 0
    assert key(0x11, 0x1D, INJ, True) == 0
    assert key(0x11, 0x1D, INJ, False) == 0
    assert sent() == [(224, True), (224, False)]
