"""Cross-platform tests for numpad key mappings and A->B lock-key state synchronization."""
from types import SimpleNamespace

from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import NullBackend
from mouseshare.input.keymap import HID_TO_WIN, WIN_SCANS, WIN_VK_DIRECT, WIN_VK_ZERO_SCAN_NAV
from mouseshare.protocol import valid_input

NUMPAD_DIGITS_AND_DOT = {
    98: ('0', 'NumpadIns'),
    89: ('1', 'NumpadEnd'),
    90: ('2', 'NumpadDown'),
    91: ('3', 'NumpadPgDn'),
    92: ('4', 'NumpadLeft'),
    93: ('5', 'NumpadClear'),
    94: ('6', 'NumpadRight'),
    95: ('7', 'NumpadHome'),
    96: ('8', 'NumpadUp'),
    97: ('9', 'NumpadPgUp'),
    99: ('.', 'NumpadDel'),
}

NUMPAD_OPERATORS = {
    84: '/',
    85: '*',
    86: '-',
    87: '+',
    88: 'NumEnter',
}

DEDICATED_NAV = {
    73: 'Insert',
    74: 'Home',
    75: 'PageUp',
    76: 'Delete',
    77: 'End',
    78: 'PageDown',
    79: 'Right',
    80: 'Left',
    81: 'Down',
    82: 'Up',
}


class LockTrackingBackend(NullBackend):
    """Test backend that tracks OS toggle-key states and translates injected numpad/nav keys."""

    def __init__(self, emit, *, num=False, caps=False, scroll=False):
        super().__init__(emit)
        self.running = True
        self.locks = {'num': num, 'caps': caps, 'scroll': scroll}
        self.toggles = []
        self.outputs = []

    def lock_states(self):
        return dict(self.locks)

    def sync_locks(self, states):
        for name, hid in (('num', 83), ('caps', 57), ('scroll', 71)):
            desired = states.get(name)
            if type(desired) is bool and self.locks[name] != desired:
                self.key(hid, True)
                self.key(hid, False)

    def key(self, key, down):
        super().key(key, down)
        if not down:
            return
        lock_name = {83: 'num', 57: 'caps', 71: 'scroll'}.get(key)
        if lock_name is not None:
            self.locks[lock_name] = not self.locks[lock_name]
            self.toggles.append(lock_name)
            return
        if key in NUMPAD_DIGITS_AND_DOT:
            digit, nav = NUMPAD_DIGITS_AND_DOT[key]
            self.outputs.append(digit if self.locks['num'] else nav)
        elif key in NUMPAD_OPERATORS:
            self.outputs.append(NUMPAD_OPERATORS[key])
        elif key in DEDICATED_NAV:
            self.outputs.append(DEDICATED_NAV[key])


def make_pair(tmp_path, *, a_locks=None, b_locks=None):
    now = [100.0]
    a_locks = a_locks or {'num': True, 'caps': False, 'scroll': False}
    b_locks = b_locks or {'num': False, 'caps': False, 'scroll': False}
    engine_a = Engine(Settings(tmp_path / 'a'), clock=lambda: now[0])
    engine_b = Engine(Settings(tmp_path / 'b'), clock=lambda: now[0])
    backend_a = LockTrackingBackend(engine_a.enqueue, **a_locks)
    backend_b = LockTrackingBackend(engine_b.enqueue, **b_locks)
    engine_a.backend, engine_b.backend = backend_a, backend_b
    sent_a, sent_b = [], []
    engine_a.session = SimpleNamespace(
        peer_name='B', peer_features=[],
        send=lambda msg: sent_a.append(msg) or engine_b.receive(msg) or True,
    )
    engine_b.session = SimpleNamespace(
        peer_name='A', peer_features=[],
        send=lambda msg: sent_b.append(msg) or engine_a.receive(msg) or True,
    )
    engine_a.peer_available = engine_b.peer_available = True
    return engine_a, engine_b, backend_a, backend_b, sent_a, sent_b


def test_windows_keymap_numlock_numpad_and_navigation_invariants():
    # NumLock capture accepts both 0x45 and 0xE045, but injection MUST use non-extended 0x45
    # because Windows SendInput(KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY, 0x45) maps to 0.
    assert WIN_SCANS[0x45] == 83
    assert WIN_SCANS[0xE045] == 83
    assert HID_TO_WIN[83] == 0x45
    assert HID_TO_WIN[57] == 0x3A
    assert HID_TO_WIN[71] == 0x46

    # Numpad 0-9 and '.' MUST be non-extended scan codes, distinct from extended navigation keys.
    for hid in NUMPAD_DIGITS_AND_DOT:
        scan = HID_TO_WIN[hid]
        assert scan & 0xE000 == 0, f'HID {hid} should be non-extended, got {hex(scan)}'
        assert WIN_SCANS[scan] == hid

    for hid in DEDICATED_NAV:
        scan = HID_TO_WIN[hid]
        assert scan & 0xE000 == 0xE000, f'HID {hid} should be extended, got {hex(scan)}'
        assert WIN_SCANS[scan] == hid

    assert HID_TO_WIN[84] == 0xE035  # Num /
    assert HID_TO_WIN[85] == 0x37    # Num *
    assert HID_TO_WIN[86] == 0x4A    # Num -
    assert HID_TO_WIN[87] == 0x4E    # Num +
    assert HID_TO_WIN[88] == 0xE01C  # Num Enter

    # Direct VK fallback covers VK_NUMPAD0..9, operators, decimal, NumLock, and Pause.
    assert {WIN_VK_DIRECT[0x60 + i] for i in range(10)} == {98, *range(89, 98)}
    assert WIN_VK_DIRECT[0x6E] == 99
    assert WIN_VK_DIRECT[0x6F] == 84
    assert WIN_VK_DIRECT[0x6A] == 85
    assert WIN_VK_DIRECT[0x6D] == 86
    assert WIN_VK_DIRECT[0x6B] == 87
    assert WIN_VK_DIRECT[0x90] == 83
    assert WIN_VK_DIRECT[0x13] == 72
    assert set(WIN_VK_ZERO_SCAN_NAV.values()) == set(DEDICATED_NAV) | {93}


def test_lock_sync_on_enter_forwards_numpad_digits_operators_and_nav_keys(tmp_path):
    engine_a, engine_b, backend_a, backend_b, sent_a, _ = make_pair(
        tmp_path,
        a_locks={'num': True, 'caps': True, 'scroll': False},
        b_locks={'num': False, 'caps': False, 'scroll': True},
    )

    # Cross from A -> B: A sends current locks in enter; B aligns all three mismatched locks once.
    engine_a.physical(dict(type='move', x=1919, y=500, dx=12, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    enter_msg = next(m for m in sent_a if m['type'] == 'enter')
    assert valid_input(enter_msg)
    assert enter_msg['locks'] == {'num': True, 'caps': True, 'scroll': False}
    assert backend_b.locks == {'num': True, 'caps': True, 'scroll': False}
    assert backend_b.toggles == ['num', 'caps', 'scroll']
    assert not backend_b.injected_keys

    # Press Numpad 0-9, '.', '/', '*', '-', '+', Enter: B receives digits and operators.
    for hid in (*NUMPAD_DIGITS_AND_DOT, *NUMPAD_OPERATORS):
        engine_a.physical(dict(type='key', key=hid, down=True))
        engine_a.physical(dict(type='key', key=hid, down=False))
    assert backend_b.outputs == [
        '0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '.',
        '/', '*', '-', '+', 'NumEnter',
    ]

    # Dedicated navigation keys remain unaffected regardless of NumLock state.
    backend_b.outputs.clear()
    for hid in DEDICATED_NAV:
        engine_a.physical(dict(type='key', key=hid, down=True))
        engine_a.physical(dict(type='key', key=hid, down=False))
    assert backend_b.outputs == list(DEDICATED_NAV.values())

    # Pressing NumLock on A while controlling B forwards HID 83 to toggle B without touching A.
    backend_b.outputs.clear()
    engine_a.physical(dict(type='key', key=83, down=True))
    engine_a.physical(dict(type='key', key=83, down=False))
    assert backend_a.locks == {'num': True, 'caps': True, 'scroll': False}
    assert backend_b.locks['num'] is False

    # With B's NumLock toggled OFF, numpad digits act as nav while operators & dedicated nav still work.
    for hid in (98, 89, 99, 84, 85, 86, 87, 88, 74, 80):
        engine_a.physical(dict(type='key', key=hid, down=True))
        engine_a.physical(dict(type='key', key=hid, down=False))
    assert backend_b.outputs == [
        'NumpadIns', 'NumpadEnd', 'NumpadDel', '/', '*', '-', '+', 'NumEnter', 'Home', 'Left',
    ]

    # Return to A: A's own lock states MUST NOT be modified!
    engine_b.send(dict(type='return', position=0.5))
    assert engine_a.state == 'local' and engine_b.state == 'local'
    assert backend_a.locks == {'num': True, 'caps': True, 'scroll': False}
    assert backend_a.toggles == []

    # Re-enter B when A still has num=True (and B was left num=False): B toggles num back ON once.
    backend_b.toggles.clear()
    engine_a.physical(dict(type='move', x=1919, y=500, dx=12, dy=0))
    assert backend_b.locks == {'num': True, 'caps': True, 'scroll': False}
    assert backend_b.toggles == ['num']

    # Return and re-enter when locks already match: zero toggles on B.
    engine_b.send(dict(type='return', position=0.5))
    backend_b.toggles.clear()
    engine_a.physical(dict(type='move', x=1919, y=500, dx=12, dy=0))
    assert backend_b.toggles == []


def test_lock_sync_numlock_off_on_a_syncs_b_off_and_oserror_does_not_abort_enter(tmp_path, monkeypatch):
    engine_a, engine_b, backend_a, backend_b, _, _ = make_pair(
        tmp_path,
        a_locks={'num': False, 'caps': False, 'scroll': False},
        b_locks={'num': True, 'caps': False, 'scroll': False},
    )
    engine_a.physical(dict(type='move', x=1919, y=500, dx=12, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    assert backend_b.locks['num'] is False
    assert backend_b.toggles == ['num']

    # Verify all numpad digits/dot follow NumLock OFF while operators & dedicated nav still work.
    for hid in (*NUMPAD_DIGITS_AND_DOT, *NUMPAD_OPERATORS, *DEDICATED_NAV):
        engine_a.physical(dict(type='key', key=hid, down=True))
        engine_a.physical(dict(type='key', key=hid, down=False))
    assert backend_b.outputs == [
        *[nav for _, nav in NUMPAD_DIGITS_AND_DOT.values()],
        *NUMPAD_OPERATORS.values(),
        *DEDICATED_NAV.values(),
    ]

    # Return to A and simulate UIPI OSError during sync_locks on B: enter must still succeed cleanly.
    engine_b.send(dict(type='return', position=0.5))
    backend_a.locks['num'] = True
    monkeypatch.setattr(backend_b, 'sync_locks', lambda states: (_ for _ in ()).throw(OSError('UIPI blocked')))
    engine_a.physical(dict(type='move', x=1919, y=500, dx=12, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
