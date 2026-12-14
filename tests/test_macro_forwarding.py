"""Cross-platform tests for Windows third-party macro forwarding and trigger passthrough."""
import os
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import NullBackend
from mouseshare.input.keymap import (
    decode_windows_key,
    is_altgr_fake_ctrl,
    parse_passthrough_triggers,
    split_trigger_text,
)
from mouseshare.protocol import valid_input
from mouseshare.security import Identity
from mouseshare.trigger_picker import KEYBOARD_KEYS, MOUSE_BUTTON_IDS
from mouseshare.ui import apply_theme


def test_parse_passthrough_triggers_supports_aliases_separators_and_reports_invalid():
    assert split_trigger_text('x1, 侧键2；F1，num0; ') == ['x1', '侧键2', 'F1', 'num0']
    buttons, keys, canonical, invalid = parse_passthrough_triggers('x1, 侧键2；f1，Middle; ~; Num+; 未知键; X1')
    assert buttons == frozenset({3, 4, 5})
    assert keys == frozenset({53, 58, 87})
    assert canonical == ['X1', 'X2', 'F1', 'Middle', 'Grave', 'NumAdd']
    assert invalid == ['未知键']


def test_parse_passthrough_triggers_modifiers_symbols_gmouse_aliases_and_buyer_set():
    # Modifiers, system keys, G-Mouse abbreviations, and mouse right button
    buttons, keys, canonical, invalid = parse_passthrough_triggers(
        '右Alt; 右Ctrl; altgr; right-alt; right_ctrl; lalt; lctrl; lshift; rshift; lwin; rwin; '
        'prtsc; pause; numlock; hm; pup; pdn; 右键; 中键; 侧键1; 侧键2'
    )
    assert invalid == []
    assert buttons == frozenset({2, 3, 4, 5})
    assert keys == frozenset({70, 72, 74, 75, 78, 83, 224, 225, 226, 227, 228, 229, 230, 231})
    assert canonical == [
        'RAlt', 'RCtrl', 'LAlt', 'LCtrl', 'LShift', 'RShift', 'LWin', 'RWin',
        'PrintScreen', 'Pause', 'NumLock', 'Home', 'PageUp', 'PageDown',
        'RightClick', 'Middle', 'X1', 'X2',
    ]

    # All symbol keys (including '-', 'num-', semicolon alias, and standalone ',' between semicolons)
    _, sym_keys, sym_canonical, sym_invalid = parse_passthrough_triggers(
        "-; =; [; ]; \\; semicolon; ,; .; /; '; `; num-"
    )
    assert sym_invalid == []
    assert sym_keys == frozenset({45, 46, 47, 48, 49, 51, 52, 53, 54, 55, 56, 86})
    assert sym_canonical == [
        'Minus', 'Equal', 'LeftBracket', 'RightBracket', 'Backslash',
        'Semicolon', 'Comma', 'Period', 'Slash', 'Quote', 'Grave', 'NumSub',
    ]

    # Left click is intentionally rejected as a passthrough trigger
    left_buttons, _, _, left_invalid = parse_passthrough_triggers('左键; LeftClick; mouse1')
    assert left_buttons == frozenset()
    assert left_invalid == ['左键', 'LeftClick', 'mouse1']

    # Buyer's exact trigger combination parses cleanly
    buyer_buttons, buyer_keys, buyer_canonical, buyer_invalid = parse_passthrough_triggers(
        '`; 1; 2; 3; 4; 5; Ins; Home; PgUp; Del; End; PgDn; 右Alt; 右Ctrl; 侧键1; 侧键2; 中键'
    )
    assert buyer_invalid == []
    assert buyer_buttons == frozenset({3, 4, 5})
    assert buyer_keys == frozenset({53, 30, 31, 32, 33, 34, 73, 74, 75, 76, 77, 78, 230, 228})
    assert buyer_canonical == [
        'Grave', '1', '2', '3', '4', '5', 'Insert', 'Home', 'PageUp',
        'Delete', 'End', 'PageDown', 'RAlt', 'RCtrl', 'X1', 'X2', 'Middle',
    ]

    # Every key/button drawn in the visual picker maps cleanly to a valid HID key or mouse button
    picker_tokens = [cap.canonical for cap in KEYBOARD_KEYS] + list(MOUSE_BUTTON_IDS)
    all_buttons, all_keys, all_canonical, all_invalid = parse_passthrough_triggers(picker_tokens)
    assert all_invalid == []
    assert len(KEYBOARD_KEYS) == 104
    assert all_buttons == frozenset({2, 3, 4, 5})
    assert len(all_keys) == 104
    assert all(4 <= code <= 231 for code in all_keys)
    assert len(all_canonical) == 108


def test_backend_passthrough_and_injected_accounting_stay_isolated_from_physical_keys():
    emitted = []
    backend = NullBackend(lambda event: emitted.append(event) or True)
    backend.configure(forward_injected=True, passthrough_triggers=['X1', 'F12'])

    # Disabled while not captured: neither passthrough nor injected forwarding activates.
    assert not backend.should_passthrough(dict(type='button', button=4, down=True))
    assert not backend.should_passthrough(dict(type='key', key=69, down=True))
    assert not backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert emitted == []

    backend.capture(True)
    assert backend.should_passthrough(dict(type='button', button=4, down=True))
    assert not backend.should_passthrough(dict(type='button', button=1, down=True))
    assert backend.should_passthrough(dict(type='key', key=69, down=True))

    # Built-in emergency shortcuts (Ctrl+Alt+F12 / Ctrl+Alt+Esc) are never bypassed.
    backend.keys.update({224, 226})
    assert not backend.should_passthrough(dict(type='key', key=69, down=True))
    backend.keys.clear()

    # Forwarded injected Alt+Q + click does not pollute physical keys/buttons or trigger shortcuts.
    sequence = [
        dict(type='key', key=226, down=True),
        dict(type='key', key=226, down=True),  # duplicate modifier down skipped
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
        dict(type='button', button=1, down=True),
        dict(type='button', button=1, down=False),
    ]
    for event in sequence:
        assert backend.forwarded_injected(event)
    assert not backend.keys and not backend.buttons
    assert not backend.forwarded_keys and not backend.forwarded_buttons
    assert [e['type'] for e in emitted] == ['key', 'key', 'key', 'key', 'button', 'button']
    assert all(e.get('_injected') is True for e in emitted)

    # Interrupted macro leaves forwarded_keys populated until capture(False) clears it.
    assert backend.forwarded_injected(dict(type='key', key=226, down=True))
    assert backend.forwarded_keys == {226}
    assert not backend.keys
    backend.capture(False)
    assert not backend.forwarded_keys and not backend.forwarded_buttons


def test_engine_forwards_injected_only_while_sending_and_strips_internal_marker(tmp_path):
    settings = Settings(tmp_path)
    settings.set(forward_injected=True, passthrough_triggers=['X1', 'F1'])
    now = [100.0]
    engine = Engine(settings, clock=lambda: now[0])
    backend = NullBackend(engine.enqueue)
    backend.running = True
    engine.backend = backend
    sent = []
    engine.session = SimpleNamespace(peer_name='Peer', peer_features=[],
                                     send=lambda msg: sent.append(msg) or True)
    engine.peer_available = True
    engine.sync_backend_settings()
    assert backend.forward_injected is True
    assert backend.passthrough_buttons == frozenset({4})
    assert backend.passthrough_keys == frozenset({58})

    # In local/receiving states, injected events are strictly ignored (never reclaim or cross).
    engine.physical(dict(type='key', key=20, down=True, _injected=True))
    assert engine.state == 'local' and not sent
    engine.receive(dict(type='enter', edge='left', position=0.5))
    assert engine.state == 'receiving'
    engine.physical(dict(type='key', key=20, down=True, _injected=True))
    engine.physical(dict(type='button', button=1, down=True, _injected=True))
    assert engine.state == 'receiving'
    engine.release(False)
    engine.peer_available = True

    # In pending -> sending states, injected macro sequence is buffered and forwarded cleanly.
    engine.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert engine.state == 'pending' and backend.captured
    engine.physical(dict(type='key', key=226, down=True, _injected=True))
    engine.receive(dict(type='entered'))
    assert engine.state == 'sending'
    engine.physical(dict(type='key', key=20, down=True, _injected=True))
    engine.physical(dict(type='key', key=20, down=False, _injected=True))
    engine.physical(dict(type='key', key=226, down=False, _injected=True))
    forwarded = [m for m in sent if m['type'] == 'key']
    assert forwarded == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
    ]
    assert all(valid_input(m) for m in forwarded)

    # Updating settings + changed command immediately re-syncs backend config.
    settings.set(forward_injected=False, passthrough_triggers=[])
    engine.handle_command(dict(action='changed'))
    assert backend.forward_injected is False and not backend.passthrough_buttons and not backend.passthrough_keys


def test_settings_ui_validates_and_persists_macro_forwarding_options(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path)
    settings.set(language='zh_CN')
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        window.stack.setCurrentIndex(1)
        window.forward_injected.setChecked(True)
        window.passthrough_triggers.setText('x1, 侧键2；f1')
        window.save_settings()
        saved = Settings(tmp_path)
        assert saved.get('forward_injected') is True
        assert saved.get('passthrough_triggers') == ['X1', 'X2', 'F1']
        assert window.passthrough_triggers.text() == 'X1; X2; F1'
        assert window.backend.forward_injected is True
        assert window.backend.passthrough_buttons == frozenset({4, 5})
        assert window.backend.passthrough_keys == frozenset({58})

        # Invalid trigger name is rejected with visible warning without clobbering saved values.
        window.passthrough_triggers.setText('X1; BadKey99')
        window.save_settings()
        assert all('BadKey99' in label.text() for label in window.saved_labels)
        assert Settings(tmp_path).get('passthrough_triggers') == ['X1', 'X2', 'F1']
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


def test_modifier_passthrough_forwards_macro_combos_and_releases_all_on_return(tmp_path):
    now = [100.0]
    settings_a = Settings(tmp_path / 'a')
    settings_b = Settings(tmp_path / 'b')
    settings_a.set(forward_injected=True, passthrough_triggers=['右Alt', '右Ctrl', 'RightClick'])

    engine_a = Engine(settings_a, clock=lambda: now[0])
    engine_b = Engine(settings_b, clock=lambda: now[0])
    backend_a = NullBackend(engine_a.enqueue)
    backend_b = NullBackend(engine_b.enqueue)
    backend_a.running = backend_b.running = True
    engine_a.backend, engine_b.backend = backend_a, backend_b
    engine_a.sync_backend_settings()

    b_received = []
    engine_a.session = SimpleNamespace(
        peer_name='B', peer_features=[],
        send=lambda msg: b_received.append(msg) or engine_b.receive(msg) or True,
    )
    engine_b.session = SimpleNamespace(
        peer_name='A', peer_features=[],
        send=lambda msg: engine_a.receive(msg) or True,
    )
    engine_a.peer_available = engine_b.peer_available = True

    def drain_a():
        while engine_a.events:
            engine_a.handle(engine_a.events.popleft())

    # Move A to B and enter sending/receiving
    engine_a.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    assert backend_a.captured
    b_received.clear()

    # 1. Press & hold physical RAlt (230): passes completely to local macro software, never reaches B.
    assert backend_a.passthrough(dict(type='key', key=230, down=True))
    assert backend_a.passthrough(dict(type='key', key=230, down=True))  # repeat stays passthrough
    assert backend_a.active_passthrough_keys == {230}
    assert not backend_a.keys and not backend_b.injected_keys

    # Macro software emits Alt+Q -> forwarded completely to B.
    for ev in (
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
    ):
        assert backend_a.forwarded_injected(ev)
    drain_a()
    assert [m for m in b_received if m['type'] == 'key'] == [
        dict(type='key', key=226, down=True),
        dict(type='key', key=20, down=True),
        dict(type='key', key=20, down=False),
        dict(type='key', key=226, down=False),
    ]
    assert not backend_b.injected_keys

    # Release physical RAlt (230): passes through to local macro software, B still has zero Alt state.
    assert backend_a.passthrough(dict(type='key', key=230, down=False))
    assert not backend_a.active_passthrough_keys and not backend_a.keys
    assert not backend_b.injected_keys

    # 2. Press physical RCtrl (228), macro emits Ctrl+Tab, and even if Ctrl+Alt are held physically
    #    before RCtrl is released, RCtrl up MUST still pass through to local OS instead of sticking.
    b_received.clear()
    assert backend_a.passthrough(dict(type='key', key=228, down=True))
    for ev in (
        dict(type='key', key=224, down=True),
        dict(type='key', key=43, down=True),
        dict(type='key', key=43, down=False),
        dict(type='key', key=224, down=False),
    ):
        assert backend_a.forwarded_injected(ev)
    drain_a()
    assert [m for m in b_received if m['type'] == 'key'] == [
        dict(type='key', key=224, down=True),
        dict(type='key', key=43, down=True),
        dict(type='key', key=43, down=False),
        dict(type='key', key=224, down=False),
    ]
    backend_a.keys.update({224, 226})
    assert backend_a.passthrough(dict(type='key', key=228, down=False))
    assert not backend_a.active_passthrough_keys
    backend_a.keys.clear()

    # 3. Macro holds Alt + Ctrl + LeftClick on B when user switches back to local -> B releases all!
    assert backend_a.passthrough(dict(type='key', key=230, down=True))
    assert backend_a.forwarded_injected(dict(type='key', key=226, down=True))
    assert backend_a.forwarded_injected(dict(type='key', key=224, down=True))
    assert backend_a.forwarded_injected(dict(type='button', button=1, down=True))
    drain_a()
    assert backend_b.injected_keys == {224, 226}
    assert backend_b.injected_buttons == {1}

    engine_a.handle_command(dict(action='panic'))
    assert engine_a.state == 'local' and engine_b.state == 'local'
    assert not backend_a.captured
    assert not backend_a.forwarded_keys and not backend_a.forwarded_buttons
    assert not backend_a.active_passthrough_keys and not backend_a.active_passthrough_buttons
    assert not backend_b.injected_keys and not backend_b.injected_buttons

    # 4. Modifier pressed BEFORE capture (already in backend.keys) must NOT be hijacked by passthrough on release.
    backend_a.keys.add(230)
    backend_a.capture(True)
    assert not backend_a.passthrough(dict(type='key', key=230, down=False))
    backend_a.physical(dict(type='key', key=230, down=False))
    assert 230 not in backend_a.keys


def test_trigger_picker_click_sync_old_config_collapsible_and_narrow_layout(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    # Seed old config with mixed aliases to verify backward-compatible loading into green keys.
    settings = Settings(tmp_path)
    settings.set(language='zh_CN', forward_injected=True, passthrough_triggers=['X1', '右Alt', 'hm'])
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        picker = window.trigger_picker
        picker.set_controls_enabled(True)
        window.stack.setCurrentIndex(1)
        window.resize(1060, 820)
        window.show()
        app.processEvents()

        # Loaded old config lights up green keys & mouse button and updates summary.
        assert picker.triggers() == ['X1', 'RAlt', 'Home']
        assert picker.mouse_buttons['X1'].isChecked()
        assert 'LeftClick' not in picker.mouse_buttons
        assert '侧键1' in picker.selected_label.text()
        assert '右Alt' in picker.selected_label.text()
        assert 'Home' in picker.selected_label.text()
        assert not picker.manual_box.isVisible()

        # Click keyboard key RCtrl and Grave directly on the canvas to select, then click again to deselect.
        rctrl_rect = picker.keyboard.key_rect('RCtrl')
        assert rctrl_rect is not None
        QTest.mouseClick(picker.keyboard, Qt.MouseButton.LeftButton, pos=rctrl_rect.center().toPoint())
        assert 'RCtrl' in picker.triggers()
        assert 'RCtrl' in window.passthrough_triggers.text()
        QTest.mouseClick(picker.keyboard, Qt.MouseButton.LeftButton, pos=rctrl_rect.center().toPoint())
        assert 'RCtrl' not in picker.triggers()

        # Click keyboard + mouse buttons (including RightClick & Middle) and save.
        for key in ('Grave', 'RCtrl'):
            rect = picker.keyboard.key_rect(key)
            assert rect is not None
            QTest.mouseClick(picker.keyboard, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
        picker.mouse_buttons['RightClick'].click()
        picker.mouse_buttons['Middle'].click()
        assert picker.triggers() == ['X1', 'RAlt', 'Home', 'Grave', 'RCtrl', 'RightClick', 'Middle']
        window.save_settings()
        assert Settings(tmp_path).get('passthrough_triggers') == [
            'X1', 'RAlt', 'Home', 'Grave', 'RCtrl', 'RightClick', 'Middle',
        ]

        # Expand collapsible manual fallback and verify two-way sync.
        picker.manual_toggle.click()
        app.processEvents()
        assert picker.manual_box.isVisible()
        window.passthrough_triggers.setText('`; 1; 右Ctrl; 侧键2')
        assert picker.triggers() == ['Grave', '1', 'RCtrl', 'X2']
        assert picker.mouse_buttons['X2'].isChecked()
        assert not picker.mouse_buttons['X1'].isChecked()

        # Switch language to English and verify live retranslation without Chinese characters.
        window.language_choice.setCurrentIndex(window.language_choice.findData('en'))
        app.processEvents()
        assert picker.selected_label.text().startswith('Selected (4):')
        assert 'Advanced: manual input' in picker.manual_toggle.text()

        # Narrow container keeps keyboard at readable minimum width (scrolls instead of crushing keys).
        picker.setFixedWidth(480)
        app.processEvents()
        assert picker.keyboard.width() >= picker.keyboard.minimumWidth()
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


def test_decode_windows_key_special_modifiers_altgr_and_zero_scan():
    # AltGr synthetic Left Ctrl uses scanCode 0x21D (bit 0x200 set on 0x1D).
    assert is_altgr_fake_ctrl(0xA2, 0x21D) is True
    assert is_altgr_fake_ctrl(0xA2, 0xE21D) is True
    assert is_altgr_fake_ctrl(0xA2, 0x1D) is False
    assert is_altgr_fake_ctrl(0xA2, 0) is False
    assert is_altgr_fake_ctrl(0xA3, 0x21D) is False

    # Unambiguous special/modifier VKs decode reliably regardless of missing/stray EXT flag or scanCode.
    cases = [
        # LWin (227): standard ext, missing ext, zero scan, high-byte scan
        (0x5B, 0x5B, 0x01, 227),
        (0x5B, 0x5B, 0x00, 227),
        (0x5B, 0x00, 0x10, 227),
        (0x5B, 0x15B, 0x00, 227),
        # RAlt (230): standard ext, missing ext, zero scan, high-byte scan
        (0xA5, 0x38, 0x21, 230),
        (0xA5, 0x38, 0x00, 230),
        (0xA5, 0x00, 0x10, 230),
        (0xA5, 0x138, 0x00, 230),
        # RWin (231) & Menu (101) & PrintScreen (70)
        (0x5C, 0x5C, 0x01, 231),
        (0x5C, 0x00, 0x10, 231),
        (0x5D, 0x5D, 0x01, 101),
        (0x5D, 0x00, 0x10, 101),
        (0x2C, 0x00, 0x10, 70),
        # RCtrl (228) & LCtrl (224): stray EXT on LCtrl must not turn it into RCtrl
        (0xA3, 0x1D, 0x01, 228),
        (0xA3, 0x11D, 0x00, 228),
        (0xA3, 0x00, 0x10, 228),
        (0xA2, 0x1D, 0x11, 224),
        (0xA2, 0x00, 0x11, 224),
        # LAlt (226): stray EXT on LAlt must not turn it into RAlt
        (0xA4, 0x38, 0x11, 226),
        (0xA4, 0x00, 0x11, 226),
        # LShift (225) & RShift (229): RShift with LLKHF_EXTENDED still maps to 229
        (0xA0, 0x2A, 0x00, 225),
        (0xA0, 0x00, 0x10, 225),
        (0xA1, 0x36, 0x01, 229),
        (0xA1, 0x36, 0x11, 229),
        (0xA1, 0x00, 0x10, 229),
        # Generic modifier VKs injected by macro tools (VK_SHIFT, VK_CONTROL, VK_MENU)
        (0x10, 0x2A, 0x10, 225),
        (0x10, 0x36, 0x11, 229),
        (0x11, 0x00, 0x10, 224),
        (0x11, 0x00, 0x11, 228),
        (0x12, 0x00, 0x10, 226),
        (0x12, 0x00, 0x11, 230),
    ]
    for vk, scan, flags, expected in cases:
        assert decode_windows_key(vk, scan, flags) == expected

    # KEYEVENTF_UNICODE text arrives as VK_PACKET with a UTF-16 unit in scanCode: never a key.
    for ch in '东中文A1':
        assert decode_windows_key(0xE7, ord(ch), 0x10) is None
    # Ordinary keys decode exactly like main: scanCode plus LLKHF_EXTENDED, no byte truncation.
    assert decode_windows_key(0x41, 0x1E, 0x00) == 4
    assert decode_windows_key(0x0D, 0x1C, 0x01) == 88
    assert decode_windows_key(0x41, 0x11E, 0x00) is None
    assert decode_windows_key(0x41, 0x11E, 0x00, lambda vk, mode: 0x1E) == 4


def test_passthrough_injected_suppresses_macro_modifier_release_restore_and_dangling_keys():
    emitted = []
    backend = NullBackend(lambda event: emitted.append(event) or True)
    backend.configure(
        forward_injected=True,
        passthrough_triggers=['LWin', 'RAlt', 'RWin', 'Menu', 'RCtrl', 'LShift', 'RShift'],
    )
    backend.capture(True)

    # 1. Macro triggered by LWin temporarily releases LWin, sends Q, then restores LWin.
    assert backend.passthrough(dict(type='key', key=227, down=True))
    assert backend.passthrough_injected(dict(type='key', key=227, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=False))
    assert backend.passthrough_injected(dict(type='key', key=227, down=True))
    assert backend.passthrough(dict(type='key', key=227, down=False))
    assert emitted == [
        dict(type='key', key=20, down=True, _injected=True),
        dict(type='key', key=20, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys and not backend.passthrough_suppressed_keys

    # 2. Macro triggered by RAlt on AltGr layout releases/restores BOTH LCtrl (extra_active) and RAlt.
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=230, down=True))
    assert backend.passthrough_injected(dict(type='key', key=224, down=False), extra_active_keys=(224,))
    assert backend.passthrough_injected(dict(type='key', key=230, down=False), extra_active_keys=(224,))
    assert backend.forwarded_injected(dict(type='key', key=226, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=False))
    assert backend.forwarded_injected(dict(type='key', key=226, down=False))
    assert backend.passthrough_injected(dict(type='key', key=224, down=True), extra_active_keys=(224,))
    assert backend.passthrough_injected(dict(type='key', key=230, down=True), extra_active_keys=(224,))
    assert backend.passthrough(dict(type='key', key=230, down=False))
    assert emitted == [
        dict(type='key', key=226, down=True, _injected=True),
        dict(type='key', key=20, down=True, _injected=True),
        dict(type='key', key=20, down=False, _injected=True),
        dict(type='key', key=226, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys and not backend.passthrough_suppressed_keys

    # 3. Macro intentionally sending LWin+D while LWin is held forwards cleanly without suppression.
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=227, down=True))
    assert not backend.passthrough_injected(dict(type='key', key=227, down=True))
    assert backend.forwarded_injected(dict(type='key', key=227, down=True))
    assert backend.forwarded_injected(dict(type='key', key=7, down=True))
    assert backend.forwarded_injected(dict(type='key', key=7, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=227, down=False))
    assert backend.forwarded_injected(dict(type='key', key=227, down=False))
    assert backend.passthrough(dict(type='key', key=227, down=False))
    assert emitted == [
        dict(type='key', key=227, down=True, _injected=True),
        dict(type='key', key=7, down=True, _injected=True),
        dict(type='key', key=7, down=False, _injected=True),
        dict(type='key', key=227, down=False, _injected=True),
    ]

    # 3b. Regression guard (Issue #3): macro releases LWin first, then intentionally presses Win+R ->
    #     because no payload was forwarded yet, the injected LWin down is forwarded (B gets full Win+R).
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=227, down=True))
    assert backend.passthrough_injected(dict(type='key', key=227, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=227, down=True))
    assert backend.forwarded_injected(dict(type='key', key=227, down=True))
    assert backend.forwarded_injected(dict(type='key', key=21, down=True))
    assert backend.forwarded_injected(dict(type='key', key=21, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=227, down=False))
    assert backend.forwarded_injected(dict(type='key', key=227, down=False))
    assert backend.passthrough(dict(type='key', key=227, down=False))
    assert emitted == [
        dict(type='key', key=227, down=True, _injected=True),
        dict(type='key', key=21, down=True, _injected=True),
        dict(type='key', key=21, down=False, _injected=True),
        dict(type='key', key=227, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys and not backend.passthrough_suppressed_keys

    # 3c. Generic VK_MENU / VK_SHIFT release-restore with right-side triggers (Issue #2):
    #     RAlt (230) held, macro releases/restores generic LAlt (226) around Q -> zero stuck LAlt on B!
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=230, down=True))
    assert backend.passthrough_injected(dict(type='key', key=226, down=False))
    assert backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=False))
    assert backend.passthrough_injected(dict(type='key', key=226, down=True))
    assert backend.passthrough(dict(type='key', key=230, down=False))
    assert emitted == [
        dict(type='key', key=20, down=True, _injected=True),
        dict(type='key', key=20, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys

    # Same for RShift (229) held + generic LShift (225) release-restore around mouse click payload.
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=229, down=True))
    assert backend.passthrough_injected(dict(type='key', key=225, down=False))
    assert backend.forwarded_injected(dict(type='button', button=1, down=True))
    assert backend.forwarded_injected(dict(type='button', button=1, down=False))
    assert backend.passthrough_injected(dict(type='key', key=225, down=True))
    assert backend.passthrough(dict(type='key', key=229, down=False))
    assert emitted == [
        dict(type='button', button=1, down=True, _injected=True),
        dict(type='button', button=1, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys

    # 3d. RAlt trigger -> macro releases RAlt, sends LAlt+Q, restores RAlt -> B gets exact LAlt+Q!
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=230, down=True))
    assert backend.passthrough_injected(dict(type='key', key=230, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=226, down=True))
    assert backend.forwarded_injected(dict(type='key', key=226, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=False))
    assert not backend.passthrough_injected(dict(type='key', key=226, down=False))
    assert backend.forwarded_injected(dict(type='key', key=226, down=False))
    assert backend.passthrough_injected(dict(type='key', key=230, down=True))
    assert backend.passthrough(dict(type='key', key=230, down=False))
    assert emitted == [
        dict(type='key', key=226, down=True, _injected=True),
        dict(type='key', key=20, down=True, _injected=True),
        dict(type='key', key=20, down=False, _injected=True),
        dict(type='key', key=226, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys and not backend.passthrough_suppressed_keys

    # 3e. Blind post-release restore (Issue #6): user releases physical LWin before macro restores LWin.
    #     The late press is held back (delivered nowhere) until a payload proves it was meant for B.
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=227, down=True))
    assert backend.passthrough_injected(dict(type='key', key=227, down=False)) == 'local'
    assert backend.forwarded_injected(dict(type='key', key=20, down=True))
    assert backend.forwarded_injected(dict(type='key', key=20, down=False))
    assert backend.passthrough(dict(type='key', key=227, down=False))
    assert backend.passthrough_injected(dict(type='key', key=227, down=True)) == 'drop'
    assert emitted == [
        dict(type='key', key=20, down=True, _injected=True),
        dict(type='key', key=20, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys and not backend.passthrough_suppressed_keys

    # 4. Dangling injected modifier press (same family, e.g. LAlt while RAlt held) is auto-released
    #    when the physical trigger key is released.
    emitted.clear()
    assert backend.passthrough(dict(type='key', key=230, down=True))
    assert backend.forwarded_injected(dict(type='key', key=226, down=True))
    assert backend.passthrough(dict(type='key', key=230, down=False))
    assert emitted == [
        dict(type='key', key=226, down=True, _injected=True),
        dict(type='key', key=226, down=False, _injected=True),
    ]
    assert not backend.forwarded_keys

    # 5. Default-off (forward_injected=False) never activates passthrough_injected.
    backend.configure(forward_injected=False, passthrough_triggers=['LWin', 'RAlt'])
    assert not backend.passthrough_injected(dict(type='key', key=227, down=False))


def test_macro_modifier_routing_is_decided_by_event_order_without_timers():
    emitted = []
    backend = NullBackend(lambda event: emitted.append(event) or True)
    backend.configure(forward_injected=True, passthrough_triggers=['LWin', 'RAlt'])
    backend.capture(True)

    def phys(key, down):
        event = dict(type='key', key=key, down=down)
        assert backend.passthrough(event) or backend.physical(event)

    def inj(key, down):
        event = dict(type='key', key=key, down=down)
        route = backend.passthrough_injected(event)
        if route:
            return route
        assert backend.forwarded_injected(event)
        return 'peer'

    def sent():
        out = [(e['key'], e['down']) for e in emitted]
        emitted.clear()
        return out

    # Late Win+D after the user let go of LWin: held back, then mirrored before D.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    phys(227, False)
    assert inj(227, True) == 'drop'
    assert inj(7, True) == inj(7, False) == 'peer'
    assert inj(227, False) == 'peer'
    assert sent() == [(20, True), (20, False), (227, True), (7, True), (7, False), (227, False)]

    # Blind late restore: dropped together with its own release. A physical press ends the wait
    # for a payload, yet the restore stays expected until LWin is pressed again.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == 'peer'
    phys(227, False)
    assert inj(227, True) == 'drop'
    assert inj(227, False) == 'drop'
    assert inj(227, True) == 'drop'
    phys(21, True)
    phys(21, False)
    assert inj(20, False) == 'peer'
    assert not backend.deferred_downs and backend.late_restore_keys == {227}
    assert sent() == [(20, True), (21, True), (21, False), (20, False)]
    phys(227, True)
    assert not backend.late_restore_keys
    phys(227, False)

    # Intentional Win+R after the release, then a restore: no lone Win tap left on B.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(227, True) == 'peer'
    assert inj(21, True) == inj(21, False) == 'peer'
    assert inj(227, False) == 'peer'
    assert inj(227, True) == 'local'
    phys(227, False)
    assert sent() == [(227, True), (21, True), (21, False), (227, False)]

    # Restore followed by a payload: Win is mirrored to B first; its release stays off A.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(227, True) == 'local'
    assert inj(7, True) == inj(7, False) == 'peer'
    assert inj(227, False) == 'drop'
    assert inj(227, True) == 'local'
    phys(227, False)
    assert sent() == [(20, True), (20, False), (227, True), (7, True), (7, False), (227, False)]

    # RAlt trigger with LAlt+Tab after the payload, then the RAlt restore.
    phys(230, True)
    assert inj(230, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, True) == 'drop'
    assert inj(43, True) == inj(43, False) == 'peer'
    assert inj(226, False) == 'drop'
    assert inj(230, True) == 'local'
    phys(230, False)
    assert sent() == [(20, True), (20, False), (226, True), (43, True), (43, False), (226, False)]
    assert not backend.forwarded_keys and not backend.mirrored_keys

    # A late press held back when capture ends is forgotten.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    phys(227, False)
    assert inj(227, True) == 'drop'
    backend.capture(False)
    assert not (backend.deferred_downs or backend.late_restore_keys or backend.pending_restores
                or backend.mirrored_keys or backend.passthrough_suppressed_keys)


def _macro_routing():
    emitted = []
    backend = NullBackend(lambda event: emitted.append(event) or True)
    backend.configure(forward_injected=True, passthrough_triggers=['LWin', 'RAlt'])
    backend.capture(True)

    def phys(key, down):
        event = dict(type='key', key=key, down=down)
        assert backend.passthrough(event) or backend.physical(event)

    def inj(key, down):
        event = dict(type='key', key=key, down=down)
        route = backend.passthrough_injected(event)
        if route:
            return route
        assert backend.forwarded_injected(event)
        return 'peer'

    def sent():
        out = [(e['key'], e['down']) for e in emitted]
        emitted.clear()
        return out

    def clean():
        return not (backend.forwarded_keys or backend.passthrough_suppressed_keys or backend.pending_restores
                    or backend.settled_restores or backend.mirrored_keys or backend.deferred_downs)

    return backend, phys, inj, sent, clean


def test_macro_generic_vk_menu_combo_rearms_ralt_family():
    """G-Mouse style for RAlt: VK_MENU release, Alt+Q, VK_MENU restore -> no lone or stuck LAlt on B."""
    backend, phys, inj, sent, clean = _macro_routing()
    phys(230, True)
    assert inj(226, False) == 'local'
    assert inj(226, True) == 'peer'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, False) == 'peer'
    assert inj(226, True) == 'drop'
    phys(230, False)
    assert sent() == [(226, True), (20, True), (20, False), (226, False)]
    assert clean() and not backend.late_restore_keys

    # The user lets go of RAlt before the restore: LAlt must not stay held on B.
    phys(230, True)
    assert inj(226, False) == 'local'
    assert inj(226, True) == 'peer'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, False) == 'peer'
    phys(230, False)
    assert inj(226, True) == 'drop'
    assert sent() == [(226, True), (20, True), (20, False), (226, False)]
    assert not backend.forwarded_keys


def test_macro_mirrored_family_key_ends_with_trigger_release():
    """A mirrored LAlt must not outlive RAlt and misroute the next macro's VK_MENU release."""
    backend, phys, inj, sent, clean = _macro_routing()
    phys(230, True)
    assert inj(230, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, True) == 'drop'
    assert inj(43, True) == inj(43, False) == 'peer'
    phys(230, False)
    assert sent() == [(20, True), (20, False), (226, True), (43, True), (43, False), (226, False)]
    assert not backend.mirrored_keys and not backend.forwarded_keys
    phys(230, True)
    assert inj(226, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, True) == 'drop'
    phys(230, False)
    assert sent() == [(20, True), (20, False)]
    assert clean()


def test_macro_cross_side_restore_released_without_payload_keeps_original_release():
    """RAlt release, payload, VK_MENU restore+release, user lets go, blind RAlt restore -> B clean."""
    backend, phys, inj, sent, clean = _macro_routing()
    phys(230, True)
    assert inj(230, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(226, True) == 'drop'
    assert inj(226, False) == 'drop'
    assert backend.passthrough_suppressed_keys == {230: {'payload_seen': True}}
    phys(230, False)
    assert inj(230, True) == 'drop'
    assert sent() == [(20, True), (20, False)]
    assert not backend.forwarded_keys


def test_macro_restore_release_pair_without_payload_is_a_no_op():
    """Macro loops (release, payload, restore, release, restore) never give B a lone Win."""
    backend, phys, inj, sent, clean = _macro_routing()
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(227, True) == 'local'
    assert inj(227, False) == 'local'
    assert inj(227, True) == 'local'
    phys(227, False)
    assert sent() == [(20, True), (20, False)]
    assert clean()

    # Also when a physical press lands between the restore and its release.
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    assert inj(227, True) == 'local'
    phys(4, True)
    phys(4, False)
    assert inj(227, False) == 'local'
    assert inj(227, True) == 'local'
    assert inj(7, True) == inj(7, False) == 'peer'
    phys(227, False)
    assert sent() == [(20, True), (20, False), (4, True), (4, False), (227, True), (7, True), (7, False),
                      (227, False)]
    assert clean()


def test_macro_slow_blind_restore_after_user_typing_stays_off_peer():
    """The late restore is expected until the trigger is pressed again, whatever is typed meanwhile."""
    backend, phys, inj, sent, clean = _macro_routing()
    phys(227, True)
    assert inj(227, False) == 'local'
    assert inj(20, True) == inj(20, False) == 'peer'
    phys(227, False)
    phys(4, True)
    phys(4, False)
    assert inj(227, True) == 'drop'
    assert sent() == [(20, True), (20, False), (4, True), (4, False)]
    assert not backend.forwarded_keys
    # A later payload after more user input does not pick up that Win.
    phys(5, True)
    phys(5, False)
    assert inj(20, True) == inj(20, False) == 'peer'
    assert sent() == [(5, True), (5, False), (20, True), (20, False)]
    # A later macro's Win+D still reaches B whole; a new LWin press ends the expectation.
    assert inj(227, True) == 'drop'
    assert inj(7, True) == inj(7, False) == 'peer'
    assert inj(227, False) == 'peer'
    assert sent() == [(227, True), (7, True), (7, False), (227, False)]
    phys(227, True)
    phys(227, False)
    assert clean() and not backend.late_restore_keys


def test_macro_diagnostics_log_default_off_ui_toggle_and_rotation(tmp_path):
    import json
    from mouseshare.macro_log import MacroDiagLog, macro_log

    # Dedicated logger instance: disabled by default, writes nothing.
    log = MacroDiagLog(capacity=16, file_limit=300)
    log.record('key', vk='0x5B', scan='0x5B', flags='0x01')
    log.flush()
    assert not (tmp_path / 'macro-diagnostics.log').exists()

    # Enabling writes JSONL records with vk/scan/flags and rotates on file_limit.
    log.configure(True, tmp_path, forward_injected=True, passthrough_triggers=['LWin', 'RAlt'])
    for i in range(6):
        log.record('key', action='passthrough', vk='0x5B', scan='0x5B', flags='0x01', seq=i)
    log.flush()
    log_path = tmp_path / 'macro-diagnostics.log'
    assert log_path.exists()
    lines = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()]
    assert lines[0]['event'] == 'diag_start'
    assert lines[0]['passthrough_triggers'] == ['LWin', 'RAlt']
    assert any(row.get('vk') == '0x5B' and row.get('scan') == '0x5B' and row.get('flags') == '0x01' for row in lines)

    # Trigger rotation when exceeding file_limit.
    for i in range(6):
        log.record('key', action='forwarded_injected', vk='0x51', scan='0x10', flags='0x10', seq=i)
    log.flush()
    assert (tmp_path / 'macro-diagnostics.previous.log').exists()
    log.configure(False)
    assert log.enabled is False

    # Settings & UI persistence: default off, toggle on/off syncs backend & singleton macro_log.
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    ui_dir = tmp_path / 'ui'
    settings = Settings(ui_dir)
    assert settings.get('macro_diagnostics') is False
    window = MainWindow(settings, Identity(ui_dir), demo=True)
    try:
        assert window.macro_diagnostics.isChecked() is False
        assert window.backend.macro_diagnostics is False
        window.macro_diagnostics.setChecked(True)
        window.save_settings()
        assert Settings(ui_dir).get('macro_diagnostics') is True
        assert window.backend.macro_diagnostics is True
        assert macro_log.enabled is True
        macro_log.flush()
        assert (ui_dir / 'macro-diagnostics.log').exists()

        window.macro_diagnostics.setChecked(False)
        window.save_settings()
        assert Settings(ui_dir).get('macro_diagnostics') is False
        assert window.backend.macro_diagnostics is False
        assert macro_log.enabled is False
    finally:
        macro_log.configure(False)
        window.shutdown()
        window.close()
        app.processEvents()


def test_trigger_picker_bottom_row_and_shift_special_keys_persist_exact_hid_codes(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path)
    settings.set(language='zh_CN', forward_injected=True)
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        picker = window.trigger_picker
        picker.set_controls_enabled(True)
        window.stack.setCurrentIndex(1)
        window.resize(1060, 820)
        window.show()
        app.processEvents()

        special = ['LWin', 'RAlt', 'RWin', 'Menu', 'RCtrl', 'LShift', 'RShift']
        for name in special:
            rect = picker.keyboard.key_rect(name)
            assert rect is not None
            QTest.mouseClick(picker.keyboard, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
        assert picker.triggers() == special
        window.save_settings()
        assert Settings(tmp_path).get('passthrough_triggers') == special
        assert window.backend.passthrough_keys == frozenset({227, 230, 231, 101, 228, 225, 229})
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


def test_unicode_macro_text_is_forwarded_not_swallowed(tmp_path):
    """VK_PACKET is not a HID key. A capable Windows peer must still receive the text."""
    assert valid_input({"type": "text", "unit": 32})
    assert valid_input({"type": "text", "unit": 0})
    assert valid_input({"type": "text", "unit": 0xFFFF, "flow": "ab" * 16})
    assert not valid_input({"type": "text", "unit": True})
    assert not valid_input({"type": "text", "unit": -1})
    assert not valid_input({"type": "text", "unit": 0x10000})
    assert not valid_input({"type": "text"})
    assert not valid_input({"type": "text", "unit": 32, "text": "hidden"})

    settings = Settings(tmp_path)
    settings.set(forward_injected=True)
    engine = Engine(settings, clock=lambda: 100.0)
    recorded = []

    class RecordingBackend(NullBackend):
        def text_unit(self, unit):
            recorded.append(unit)

    backend = RecordingBackend(engine.enqueue)
    backend.running = True
    engine.backend = backend
    sent = []
    engine.session = SimpleNamespace(
        peer_name='Peer', peer_features=[], send=lambda msg: sent.append(msg) or True)
    engine.peer_available = True
    engine.state = 'sending'

    engine.physical(dict(type='text', unit=32, _injected=True))
    assert sent == []  # Older peer: do not emit a message it would reject.

    engine.session.peer_features = ['text-input-v1']
    engine.physical(dict(type='text', unit=32, _injected=True))
    engine.physical(dict(type='text', unit=True, _injected=True))
    assert sent == [dict(type='text', unit=32)]
    assert valid_input(sent[0])

    # Text during the handoff window is kept. Moves in that window are still discarded.
    engine.state = 'pending'
    engine.physical(dict(type='text', unit=33, _injected=True))
    engine.physical(dict(type='move', dx=4, dy=0, _injected=True))
    assert engine.pending_events == [dict(type='text', unit=33)]
    assert engine.pending_moves_discarded == 1
    engine.receive(dict(type='entered'))
    assert sent[-1] == dict(type='text', unit=33)
    assert engine.state == 'sending'

    engine.state = 'local'
    engine.physical(dict(type='text', unit=32, _injected=True))
    assert sent == [dict(type='text', unit=32), dict(type='text', unit=33)]

    engine.state = 'receiving'
    engine.receive(dict(type='text', unit=32))
    engine.receive(dict(type='text', unit=True))
    assert recorded == [32]

    # A Win that was held back until a payload must be mirrored before the text, not dropped.
    emitted = []
    route = NullBackend(lambda event: emitted.append(event) or True)
    route.configure(forward_injected=True, passthrough_triggers=['LWin'])
    route.capture(True)
    assert route.passthrough(dict(type='key', key=227, down=True))
    assert route.passthrough_injected(dict(type='key', key=227, down=False)) == 'local'
    assert route.forwarded_injected(dict(type='key', key=20, down=True))
    assert route.forwarded_injected(dict(type='key', key=20, down=False))
    assert route.passthrough(dict(type='key', key=227, down=False))
    assert route.passthrough_injected(dict(type='key', key=227, down=True)) == 'drop'
    emitted.clear()
    assert route.forwarded_injected(dict(type='text', unit=32))
    assert emitted == [
        dict(type='key', key=227, down=True, _injected=True),
        dict(type='text', unit=32, _injected=True),
    ]

    from mouseshare.input.keymap import packet_hook_action, unicode_key_inputs
    from mouseshare.network import input_features

    assert packet_hook_action(0xE7, 32, True) == ("text", 32)
    assert packet_hook_action(0xE7, 0x10020, False) == ("swallow", None)
    assert packet_hook_action(0x41, 0x1E, True) == ("", None)
    assert decode_windows_key(0xE7, 32, 0x10) is None
    down, up = unicode_key_inputs(32)
    assert down == (0, 32, 0x0004)
    assert up == (0, 32, 0x0006)
    assert down[2] & 0x0008 == 0 and up[2] & 0x0008 == 0
    windows = input_features("Windows")
    other = input_features("Darwin")
    assert windows[:-1] == other
    assert windows[-1] == "text-input-v1"
    assert "text-input-v1" not in other
