"""Cross-platform tests for Windows third-party macro forwarding and trigger passthrough."""
import os
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import NullBackend
from mouseshare.input.keymap import parse_passthrough_triggers, split_trigger_text
from mouseshare.protocol import valid_input
from mouseshare.security import Identity
from mouseshare.ui import apply_theme


def test_parse_passthrough_triggers_supports_aliases_separators_and_reports_invalid():
    assert split_trigger_text('x1, 侧键2；F1，num0; ') == ['x1', '侧键2', 'F1', 'num0']
    buttons, keys, canonical, invalid = parse_passthrough_triggers('x1, 侧键2；f1，Middle; ~; Num+; 未知键; X1')
    assert buttons == frozenset({3, 4, 5})
    assert keys == frozenset({53, 58, 87})
    assert canonical == ['X1', 'X2', 'F1', 'Middle', 'Grave', 'NumAdd']
    assert invalid == ['未知键']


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
