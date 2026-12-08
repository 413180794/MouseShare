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
