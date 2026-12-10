"""Cross-platform tests for game modifier resync, stale key recovery, and elevation UX."""
import os
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.elevation import build_relaunch_args
from mouseshare.engine import Engine
from mouseshare.input.base import NullBackend
from mouseshare.protocol import valid_input
from mouseshare.security import Identity
from mouseshare.ui import apply_theme


class ModifierTestBackend(NullBackend):
    def __init__(self, emit):
        super().__init__(emit)
        self.running = True
        self.physical_held_keys = set()
        self.physical_held_buttons = set()
        self.elevated = False
        self.fg_elevated = (False, '')
        self.key_log = []

    def key(self, key, down):
        super().key(key, down)
        self.key_log.append((key, down))

    def reconcile_physical(self):
        for key in tuple(self.keys):
            if key not in self.physical_held_keys:
                self.recovered_releases += 1
                self.physical(dict(type='key', key=key, down=False))
        for button in tuple(self.buttons):
            if button not in self.physical_held_buttons:
                self.recovered_releases += 1
                self.physical(dict(type='button', button=button, down=False))

    def active_modifiers(self):
        active = sorted(k for k in self.physical_held_keys if 224 <= k <= 231)
        for k in range(224, 232):
            if k in self.physical_held_keys:
                self.keys.add(k)
            else:
                self.keys.discard(k)
        return active

    def is_elevated(self):
        return self.elevated

    def foreground_elevated(self):
        return self.fg_elevated


def make_pair(tmp_path):
    now = [100.0]
    engine_a = Engine(Settings(tmp_path / 'a'), clock=lambda: now[0])
    engine_b = Engine(Settings(tmp_path / 'b'), clock=lambda: now[0])
    backend_a = ModifierTestBackend(engine_a.enqueue)
    backend_b = ModifierTestBackend(engine_b.enqueue)
    engine_a.backend, engine_b.backend = backend_a, backend_b
    sent_a = []
    engine_a.session = SimpleNamespace(
        peer_name='B', peer_features=[],
        send=lambda msg: sent_a.append(msg) or engine_b.receive(msg) or True,
    )
    engine_b.session = SimpleNamespace(
        peer_name='A', peer_features=[],
        send=lambda msg: engine_a.receive(msg) or True,
    )
    engine_a.peer_available = engine_b.peer_available = True
    return engine_a, engine_b, backend_a, backend_b, sent_a, now


def test_protocol_validates_enter_modifiers():
    assert valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[226]))
    assert valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[224, 226]))
    assert valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[]))
    assert not valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[8]))
    assert not valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[232]))
    assert not valid_input(dict(type='enter', edge='right', position=0.5, modifiers=[True]))
    assert not valid_input(dict(type='enter', edge='right', position=0.5, modifiers=list(range(224, 233))))
    assert not valid_input(dict(type='key', key=8, down=True, modifiers=[226]))


def test_enter_resyncs_held_alt_and_swaps_ctrl_meta_on_receiver(tmp_path):
    engine_a, engine_b, backend_a, backend_b, sent_a, _ = make_pair(tmp_path)

    # Simulate Alt (226) already held physically on A when crossing (e.g., missed keydown in A's game).
    backend_a.physical_held_keys.add(226)
    # Also seed a stale lingering injected key on B to confirm sync_modifiers resets B cleanly first.
    backend_b.injected_keys.add(225)

    engine_a.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    enter_msg = next(m for m in sent_a if m['type'] == 'enter')
    assert valid_input(enter_msg)
    assert enter_msg['modifiers'] == [226]
    # B released stale Shift (225) and pressed LAlt (226).
    assert backend_b.key_log == [(225, False), (226, True)]
    assert backend_b.injected_keys == {226}

    # Pressing E (8) on A now delivers Alt+E on B!
    backend_a.physical(dict(type='key', key=8, down=True))
    backend_a.physical(dict(type='key', key=8, down=False))
    backend_a.physical_held_keys.discard(226)
    backend_a.physical(dict(type='key', key=226, down=False))
    while engine_a.events:
        engine_a.handle(engine_a.events.popleft())
    assert backend_b.key_log == [(225, False), (226, True), (8, True), (8, False), (226, False)]
    assert not backend_b.injected_keys and not backend_a.keys

    # Return to A and test swap_ctrl_meta on B when LCtrl (224) is held across crossing.
    engine_b.send(dict(type='return', position=0.5))
    engine_b.settings.set(swap_ctrl_meta=True)
    backend_b.key_log.clear()
    backend_a.physical_held_keys.add(224)
    engine_a.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert backend_b.injected_keys == {227}
    assert backend_b.key_log == [(227, True)]


def test_tick_reconciles_stale_alt_so_edge_crossing_recovers_but_real_held_key_stays_blocked(tmp_path):
    engine_a, engine_b, backend_a, backend_b, _, now = make_pair(tmp_path)

    # Phantom stuck LAlt (226) in backend_a.keys while physically NOT held:
    # tick() reconciles it cleanly so the next edge crossing succeeds.
    backend_a.keys.add(226)
    now[0] += 1.0
    engine_a.tick()
    assert backend_a.recovered_releases == 1
    assert not backend_a.keys
    engine_a.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'

    # Return, then test a genuinely held key (physically down): tick() preserves it and crossing stays blocked.
    engine_b.send(dict(type='return', position=0.5))
    backend_a.keys.add(226)
    backend_a.physical_held_keys.add(226)
    now[0] += 1.0
    engine_a.tick()
    engine_a.physical(dict(type='move', x=1919, y=500, dx=10, dy=0))
    assert engine_a.state == 'local' and 226 in backend_a.keys


def test_switch_peer_clears_hotkey_modifiers_so_alt_e_is_not_dropped(tmp_path):
    engine_a, engine_b, backend_a, backend_b, _, _ = make_pair(tmp_path)

    # Ctrl+Alt+Space leaves Ctrl (224) and Alt (226) in backend_a.keys before switch_peer runs.
    backend_a.keys.update({224, 226})
    engine_a.handle_command(dict(action='switch_peer'))
    assert engine_a.state == 'sending' and engine_b.state == 'receiving'
    assert not backend_a.keys

    # Pressing physical Alt+E through backend_a.physical() MUST NOT drop Alt due to stale self.keys.
    assert backend_a.physical(dict(type='key', key=226, down=True))
    assert backend_a.physical(dict(type='key', key=8, down=True))
    assert backend_a.physical(dict(type='key', key=8, down=False))
    assert backend_a.physical(dict(type='key', key=226, down=False))
    while engine_a.events:
        engine_a.handle(engine_a.events.popleft())
    assert backend_b.key_log == [(226, True), (8, True), (8, False), (226, False)]


def test_elevated_foreground_status_and_ui_notice(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    engine_a, _, backend_a, _, _, now = make_pair(tmp_path)
    statuses = []
    engine_a.notify = statuses.append

    backend_a.fg_elevated = (True, 'mhmain.exe')
    now[0] += 1.0
    engine_a.tick()
    assert engine_a.elevated_foreground == 'mhmain.exe'
    assert statuses[-1]['elevated_foreground'] == 'mhmain.exe'
    assert statuses[-1]['elevated'] is False

    settings = Settings(tmp_path / 'ui')
    settings.set(language='zh_CN')
    window = MainWindow(settings, Identity(tmp_path / 'ui'), demo=True)
    try:
        window.show_status(statuses[-1])
        assert 'mhmain.exe' in window.notice_label.text()
        assert '以管理员身份重启' in window.notice_label.text()

        # Verify run_as_admin setting persists cleanly.
        window.run_as_admin.setChecked(True)
        window.save_settings()
        assert Settings(tmp_path / 'ui').get('run_as_admin') is True
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


def test_build_relaunch_args_for_frozen_and_source_modes():
    exe, args = build_relaunch_args(
        ['--minimized', '--wait-pid', '111', '--elevated-attempt'],
        frozen=True,
        executable=r'C:\Program Files\MouseShare\MouseShare.exe',
        wait_pid=222,
    )
    assert exe == r'C:\Program Files\MouseShare\MouseShare.exe'
    assert args == ['--minimized', '--wait-pid', '222', '--elevated-attempt']

    exe2, args2 = build_relaunch_args(
        ['--wait-pid=99', '--diagnostics'],
        frozen=False,
        executable=r'C:\Python312\python.exe',
        wait_pid=333,
    )
    assert exe2 == r'C:\Python312\python.exe'
    assert args2 == ['-m', 'mouseshare', '--diagnostics', '--wait-pid', '333', '--elevated-attempt']
