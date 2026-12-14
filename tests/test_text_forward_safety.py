"""Unicode macro text stays inside one share, or is cancelled without a local mistype."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.i18n import set_language
from mouseshare.input.base import NullBackend
from mouseshare.input.keymap import classify_text_unit
from mouseshare.protocol import valid_input
from mouseshare.security import Identity
from mouseshare.ui import apply_theme

FLOW = 'ab' * 16
HI, LO = 0xD83D, 0xDE00


class RecordingBackend(NullBackend):
    def __init__(self, emit):
        super().__init__(emit)
        self.units = []

    def text_unit(self, unit):
        self.units.append(unit)


def peer(name, features, sink, peer_os=''):
    return SimpleNamespace(
        peer_name=name, peer_id=name * 32, peer_features=list(features), peer_os=peer_os,
        connected=True, send=lambda message: sink.append(dict(message)) or True)


def engine_for(tmp_path, features, sink, peer_os=''):
    settings = Settings(tmp_path)
    settings.set(forward_injected=True)
    notices = []
    engine = Engine(settings, clock=lambda: 100.0, auxiliary=lambda event: notices.append(dict(event)))
    backend = RecordingBackend(engine.enqueue)
    backend.running = True
    engine.backend = backend
    engine.session = peer('peer', features, sink, peer_os)
    engine.sessions = {engine.session.peer_id: engine.session}
    engine.peer_available = True
    engine.flow = FLOW
    engine.state = 'sending'
    engine.controller = True
    engine.notices = notices
    return engine


def test_unsupported_peer_is_counted_and_not_described_as_delivered(tmp_path):
    sent = []
    engine = engine_for(tmp_path, [], sent, peer_os='')
    engine.physical(dict(type='text', unit=0x4F60, _injected=True))
    engine.physical(dict(type='text', unit=0x597D, _injected=True))
    assert sent == []
    assert engine.state == 'sending'
    assert engine.text_unsupported_dropped == 2
    assert [event['type'] for event in engine.notices] == ['text_unsupported']
    assert engine.notices[0]['count'] == 1
    assert engine.notices[0]['peer_os'] == ''
    assert '0x4F60' not in str(engine.notices)
    text = str(engine.text_notice)
    assert '没有声明平台' in text and '2' in text and '没有发到对端' in text
    assert '收到' not in text
    set_language('en')
    english = engine.text_notice.render()
    assert 'did not declare a platform' in english
    assert 'were not delivered' in english and 'received' not in english.lower()
    set_language('zh_CN')

    engine.session.peer_os = 'Darwin'
    engine._text_notice_key = None
    engine.text_unsupported_dropped = 0
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    assert 'macOS' in str(engine.text_notice) and '该平台不接收' in str(engine.text_notice)
    set_language('en')
    assert 'macOS' in engine.text_notice.render() and 'does not accept Unicode text' in engine.text_notice.render()
    set_language('zh_CN')

    engine.session.peer_os = 'Windows'
    engine._text_notice_key = None
    engine.text_unsupported_dropped = 0
    engine.physical(dict(type='text', unit=0x42, _injected=True))
    assert '这一版本没有' in str(engine.text_notice)
    set_language('en')
    assert 'this version has no Unicode text forwarding' in engine.text_notice.render()
    set_language('zh_CN')
    assert engine.text_forward_supported() is False


def test_notice_is_once_per_share_and_visible(tmp_path):
    sent = []
    engine = engine_for(tmp_path, [], sent, peer_os='Linux')
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    engine.physical(dict(type='text', unit=0x42, _injected=True))
    assert len(engine.notices) == 1
    assert '2' in str(engine.text_notice)

    other = []
    engine.begin(peer('next', [], other, 'Linux'), 'right', 0.5, keep_capture=True)
    assert engine.text_unsupported_dropped == 0
    assert engine.text_notice == ''
    engine.state = 'sending'
    engine.physical(dict(type='text', unit=0x43, _injected=True))
    assert len(engine.notices) == 2
    assert engine.text_unsupported_dropped == 1
    assert other == [] or all(item.get('type') != 'text' for item in other)

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path / 'ui')
    settings.set(language='zh_CN')
    window = MainWindow(settings, Identity(settings.directory), demo=True)
    try:
        state = dict(state='sending', ready=True, connected=True, peer_name='Peer', peer_available=True,
                     game=False, manual_game=False, auto_reason='', paused=False, error='',
                     system_blocked=False, elevated_foreground='')
        window.show_status(dict(state, text_notice=engine.text_notice))
        assert 'Linux' in window.notice_label.text()
        assert '没有发到对端' in window.notice_label.text()
        set_language('en')
        from mouseshare.i18n_widgets import retranslate_widgets
        retranslate_widgets()
        assert 'were not delivered' in window.notice_label.text()
        assert 'Linux' in window.notice_label.text()
        set_language('zh_CN')
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


def test_surrogate_pair_is_atomic_per_session(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    receiver = engine_for(tmp_path / 'b', ['text-input-v1'], [])
    receiver.state = 'receiving'

    def deliver(message):
        sent.append(dict(message))
        if message.get('type') == 'text':
            receiver.receive(dict(message), receiver.session)
        return True

    engine.session.send = deliver
    engine.physical(dict(type='text', unit=HI, _injected=True))
    assert sent == [] and receiver.backend.units == []
    engine.physical(dict(type='text', unit=LO, _injected=True))
    assert [item['unit'] for item in sent] == [HI, LO]
    assert receiver.backend.units == [HI, LO]
    assert engine._text_high is None and receiver._remote_high is None

    engine.release(True)
    assert engine._text_cancel_low is False
    receiver.receive(dict(type='release', flow=FLOW), receiver.session)
    assert receiver._remote_high is None


def test_split_pair_is_not_delivered_to_the_next_peer(tmp_path):
    first, second = [], []
    engine = engine_for(tmp_path, ['text-input-v1', 'multi-v1'], first)
    engine.session.send = lambda message: first.append(dict(message)) or True
    other = peer('other', ['text-input-v1', 'multi-v1'], second)
    engine.sessions[other.peer_id] = other
    engine.physical(dict(type='text', unit=HI, _injected=True))
    engine.begin(other, 'left', 0.25, keep_capture=True)
    assert engine._text_high is None and engine._text_cancel_low
    assert all(item.get('type') != 'text' for item in first)
    engine.state = 'sending'
    engine.physical(dict(type='text', unit=LO, _injected=True))
    assert all(item.get('type') != 'text' for item in second)
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    assert [item.get('unit') for item in second if item.get('type') == 'text'] == [0x41]


def test_receiver_drops_a_held_high_on_release_and_does_not_pair_across_flows(tmp_path):
    engine = engine_for(tmp_path, ['text-input-v1'], [])
    engine.state = 'receiving'
    engine.receive(dict(type='text', unit=HI, flow=FLOW), engine.session)
    assert engine.backend.units == [] and engine._remote_high == HI
    engine.receive(dict(type='release', flow=FLOW), engine.session)
    assert engine._remote_high is None and engine.backend.units == []
    engine.state = 'receiving'
    engine.flow = 'cd' * 16
    engine.receive(dict(type='text', unit=LO, flow=engine.flow), engine.session)
    assert engine.backend.units == []


def test_illegal_units_are_not_injected_and_old_frames_still_parse(tmp_path):
    assert valid_input({'type': 'text', 'unit': 0})
    assert valid_input({'type': 'text', 'unit': 0xFFFF, 'flow': FLOW})
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    receiver = engine_for(tmp_path / 'b', ['text-input-v1'], [])
    receiver.state = 'receiving'
    engine.session.send = lambda message: sent.append(dict(message)) or receiver.receive(dict(message), receiver.session) or True
    for unit in (0xDC00, 0x0000, 0x000D, 0x001B, 0x0008, 0x007F):
        engine.physical(dict(type='text', unit=unit, _injected=True))
        receiver.receive(dict(type='text', unit=unit, flow=FLOW), receiver.session)
    engine.physical(dict(type='text', unit=0x2028, _injected=True))
    assert [item.get('unit') for item in sent] == [0x2028]
    assert receiver.backend.units == [0x2028]
    assert engine.state == 'sending'
    assert classify_text_unit(True) == 'invalid'
    assert classify_text_unit(HI) == 'high' and classify_text_unit(LO) == 'low'


def test_failed_second_unit_cancels_the_character(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    receiver = engine_for(tmp_path / 'b', ['text-input-v1'], [])
    receiver.state = 'receiving'
    texts = []

    def deliver(message):
        if message.get('type') == 'text':
            texts.append(message['unit'])
            if len(texts) == 2:
                return False
            receiver.receive(dict(message), receiver.session)
        elif message.get('type') == 'release':
            receiver.receive(dict(message), receiver.session)
        sent.append(dict(message))
        return message.get('type') != 'text' or len(texts) < 2

    engine.session.send = deliver
    engine.physical(dict(type='text', unit=HI, _injected=True))
    engine.physical(dict(type='text', unit=LO, _injected=True))
    assert receiver.backend.units == []
    assert receiver._remote_high is None
    assert engine.state == 'local'


def test_pending_and_queue_overflow_cancel_text(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    engine.state = 'pending'
    engine.pending_events = [dict(type='key', key=4, down=True) for _ in range(256)]
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    assert engine.state == 'local' and engine.text_overflow_hold
    assert all(item.get('type') != 'text' for item in sent)
    assert engine.text_overflow_dropped == 1

    sent.clear()
    engine = engine_for(tmp_path / 'pair', ['text-input-v1'], sent)
    engine.state = 'pending'
    engine.physical(dict(type='text', unit=HI, _injected=True))
    engine.pending_events = [dict(type='key', key=4, down=True) for _ in range(255)]
    engine.physical(dict(type='text', unit=LO, _injected=True))
    assert all(item.get('type') != 'text' for item in sent)
    assert engine.text_overflow_hold and engine.state == 'local'

    engine = engine_for(tmp_path / 'queue', ['text-input-v1'], [])
    for _ in range(2049):
        engine.events.append(dict(type='move', dx=0, dy=0))
    assert engine.enqueue(dict(type='text', unit=0x41, _injected=True)) is False
    assert engine.text_overflow_hold
    assert engine.events[-1] == dict(type='command', action='panic')


def test_long_scalar_input_stays_in_order(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    units = [0x4E00 + (index % 200) for index in range(1500)]
    for unit in units:
        engine.physical(dict(type='text', unit=unit, _injected=True))
    assert [item['unit'] for item in sent] == units
    assert engine.state == 'sending' and engine.text_notice == ''
    engine.physical(dict(type='key', key=224, down=True, _injected=True))
    engine.physical(dict(type='key', key=4, down=True, _injected=True))
    assert [item['type'] for item in sent[-2:]] == ['key', 'key']


def test_local_and_disabled_forwarding_do_not_emit_text(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    engine.state = 'local'
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    engine.state = 'receiving'
    engine.physical(dict(type='text', unit=0x42, _injected=True))
    assert sent == []


HOOK = r'''
import ctypes, json, os, sys
from pathlib import Path

class FakeDLL:
    def __init__(self, name, **kwargs):
        self.name = name

    def __getattr__(self, attr):
        if attr.startswith("_"):
            raise AttributeError(attr)
        def fn(*args, **kwargs):
            if attr == "CallNextHookEx":
                return 0
            if attr == "SendInput":
                return 1
            return 0
        return fn

ctypes.WinDLL = FakeDLL
ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE
sys.path.insert(0, sys.argv[1])
import mouseshare.input.windows as native

class Shield:
    def set_enabled(self, enabled):
        pass

native.WindowsCursorShield = Shield
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.macro_log import macro_log

root = Path(sys.argv[2])
settings = Settings(root)
settings.set(forward_injected=True, macro_diagnostics=True)
sent = []
engine = Engine(settings, clock=lambda: 100.0)
backend = engine.backend = native.WindowsBackend(engine.enqueue)
backend.running = True
backend.bounds = lambda: (0, 0, 1920, 1080)
backend.monitors = lambda: [dict(id="t", x=0, y=0, w=1920, h=1080, primary=True)]
backend.move = lambda x, y: None
engine.session = type("S", (), {})()
engine.session.peer_name = "B"
engine.session.peer_id = "b" * 64
engine.session.peer_features = ["text-input-v1"]
engine.session.peer_os = "Windows"
engine.session.send = lambda message: sent.append(dict(message)) or True
engine.sessions = {engine.session.peer_id: engine.session}
engine.flow = "ab" * 16
engine.state = "sending"
engine.controller = True
backend.captured = True
backend.configure(forward_injected=True, macro_diagnostics=True)
macro_log.configure(True, root, forward_injected=True)

def hook(vk, scan, down, flags=0x10):
    value = native.KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80), dwExtraInfo=0)
    return backend.key_proc(0, 0x0100 if down else 0x0101, ctypes.addressof(value))

def drain():
    while engine.events:
        engine.handle(engine.events.popleft())

out = {}
out["bmp"] = [hook(0xE7, 0x4F60, True), hook(0xE7, 0x4F60, False)]
drain()
out["bmp_units"] = [item.get("unit") for item in sent if item.get("type") == "text"]
sent.clear()
out["pair"] = [hook(0xE7, 0xD83D, True), hook(0xE7, 0xD83D, False), hook(0xE7, 0xDE00, True), hook(0xE7, 0xDE00, False)]
drain()
out["pair_units"] = [item.get("unit") for item in sent if item.get("type") == "text"]
sent.clear()
hook(0xE7, 0xD83D, True); hook(0xE7, 0xD83D, False); drain()
engine.release(True); drain()
out["split_low"] = hook(0xE7, 0xDE00, True)
out["split_low_up"] = hook(0xE7, 0xDE00, False)
out["after_split_bmp"] = hook(0xE7, 0x41, True)
out["split_wire"] = [item.get("type") for item in sent]
out["split_state"] = engine.state
sent.clear()
engine.state = "sending"
engine.flow = "cd" * 16
backend.captured = True
engine.session.peer_features = []
engine.session.peer_os = "Darwin"
hook(0xE7, 0x4F60, True); hook(0xE7, 0x4F60, False); drain()
hook(0xE7, 0x597D, True); drain()
out["unsupported_wire"] = [item.get("type") for item in sent]
out["unsupported_count"] = engine.text_unsupported_dropped
out["unsupported_aux_would_be"] = engine.text_notice != ""
macro_log.flush()
log = (root / "macro-diagnostics.log").read_text(encoding="utf-8")
rows = [json.loads(line) for line in log.splitlines() if line.strip()]
out["actions"] = [row.get("action") for row in rows if row.get("event") == "key"]
out["log_has_unit"] = ("4F60" in log.upper()) or ("20320" in log) or ("你" in log)
engine.session.peer_features = ["text-input-v1"]
engine.state = "sending"
backend.captured = True
engine.events.clear()
for _ in range(2049):
    engine.events.append(dict(type="move", dx=0, dy=0))
out["overflow_first"] = hook(0xE7, 0x41, True)
out["overflow_next"] = hook(0xE7, 0x42, True)
drain()
out["overflow_after_panic"] = hook(0xE7, 0x43, True)
out["physical_clears"] = hook(0x41, 0x1E, True, flags=0)
out["local_after_physical"] = hook(0xE7, 0x44, True)
out["hold_after_physical"] = engine.text_overflow_hold
out["state_after_overflow"] = engine.state
print(json.dumps(out))
'''


def test_hook_cancels_split_text_and_does_not_log_it_as_forwarded(tmp_path):
    script = tmp_path / 'hook.py'
    script.write_text(HOOK, encoding='utf-8')
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['HOME'] = str(tmp_path / 'home')
    completed = subprocess.run(
        [sys.executable, str(script), str(Path(__file__).resolve().parents[1]), str(tmp_path / 'diag')],
        check=False, capture_output=True, text=True, env=env)
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    assert out['bmp'] == [1, 1] and out['bmp_units'] == [0x4F60]
    assert out['pair'] == [1, 1, 1, 1] and out['pair_units'] == [HI, LO]
    assert out['split_low'] == 1 and out['split_low_up'] == 1
    assert out['after_split_bmp'] == 0
    assert 'text' not in out['split_wire']
    assert out['unsupported_wire'] == []
    assert out['unsupported_count'] == 2
    assert out['actions'].count('dropped_text_unsupported') == 2
    # Capable downs are logged as forwarded. The unsupported downs are not.
    # The held high is logged before release cancels it; its low is not logged as forwarded.
    assert out['actions'].count('forwarded_injected') == 4
    assert out['log_has_unit'] is False
    assert out['overflow_first'] == 1 and out['overflow_next'] == 1 and out['overflow_after_panic'] == 1
    assert out['physical_clears'] == 0 and out['local_after_physical'] == 0
    assert out['hold_after_physical'] is False


def test_cancel_guard_is_bounded_and_covers_non_text_cancels(tmp_path):
    sent = []
    engine = engine_for(tmp_path, ['text-input-v1'], sent)
    clock = {'now': 100.0}
    engine.clock = lambda: clock['now']

    def test_normal_release_does_not_arm():
        engine.release(True)
        assert engine.state == 'local' and engine.text_overflow_hold is False
        assert engine.text_notice == ''

    engine.state = 'sending'
    engine.controller = True
    test_normal_release_does_not_arm()

    engine = engine_for(tmp_path / 'send', ['text-input-v1'], [])
    engine.clock = lambda: clock['now']
    engine.session.send = lambda message: message.get('type') != 'text'
    engine.physical(dict(type='text', unit=0x41, _injected=True))
    assert engine.state == 'local' and engine.text_overflow_hold
    assert engine._text_guard_until == 101.0
    notice = str(engine.text_notice)
    assert '发送失败' in notice and '41' not in notice and '0x' not in notice
    assert [event['type'] for event in engine.notices] == ['text_cancelled']
    assert engine.notices[0]['reason'] == 'send'
    clock['now'] = 100.4
    assert engine.arm_text_cancel_guard('queue') == 'kept'
    assert engine._text_guard_until == 101.0
    assert len(engine.notices) == 1
    assert engine.swallow_cancelled_text('text') is True
    assert engine._text_guard_until == 101.0
    clock['now'] = 101.0
    assert engine.swallow_cancelled_text('text') is False
    assert engine.text_overflow_hold is False and engine.text_notice == ''

    engine = engine_for(tmp_path / 'queue', ['text-input-v1'], [])
    for _ in range(2049):
        engine.events.append(dict(type='key', key=4, down=True))
    assert engine.enqueue(dict(type='key', key=4, down=False)) is False
    assert engine.text_overflow_hold
    assert '输入队列已满' in str(engine.text_notice)
    assert '语音听写' in str(engine.text_notice) and '1 秒' in str(engine.text_notice)
    try:
        set_language('en')
        assert 'input queue is full' in engine.text_notice.render()
        assert 'was not sent' in engine.text_notice.render()
        assert '1 second' in engine.text_notice.render()
        assert 'dictation' in engine.text_notice.render().lower()
    finally:
        set_language('zh_CN')

    quiet = engine_for(tmp_path / 'off', ['text-input-v1'], [])
    quiet.settings.set(forward_injected=False)
    quiet.backend.forward_injected = False
    for _ in range(2049):
        quiet.events.append(dict(type='move', dx=1, dy=0))
    assert quiet.enqueue(dict(type='key', key=4, down=True)) is False
    assert quiet.text_overflow_hold is False

    pending = engine_for(tmp_path / 'pending', ['text-input-v1'], [])
    pending.state = 'pending'
    pending.pending_since = 100.0
    for _ in range(256):
        pending.physical(dict(type='key', key=4, down=True))
    pending.physical(dict(type='key', key=5, down=True))
    assert pending.state == 'local' and pending.text_overflow_hold
    assert '输入过多' in str(pending.text_notice)

    timing = engine_for(tmp_path / 'timeout', ['text-input-v1'], [])
    timing.clock = lambda: clock['now']
    timing.state = 'pending'
    timing.pending_since = 100.0
    clock['now'] = 102.0
    timing.tick()
    assert timing.state == 'local' and timing.text_overflow_hold
    assert '超时' in str(timing.text_notice)
    clock['now'] = 100.0

    screen = engine_for(tmp_path / 'screen', ['text-input-v1'], [])
    screen.clock = lambda: clock['now']
    screen.tick()
    clock['now'] = 101.0
    screen.backend.bounds = lambda: (0, 0, 800, 600)
    screen.tick()
    assert screen.state == 'local' and screen.text_overflow_hold
    assert '屏幕' in str(screen.text_notice)

    locked = engine_for(tmp_path / 'system', ['text-input-v1'], [])
    locked.clock = lambda: clock['now']
    locked.tick()
    clock['now'] = 102.0
    locked.state = 'sending'
    locked.backend.desktop_active = lambda: False
    locked.tick()
    assert locked.system_blocked and locked.text_overflow_hold
    assert '系统暂停' in str(locked.text_notice)

    gone = engine_for(tmp_path / 'disc', ['text-input-v1'], [])
    gone_clock = {'now': 100.0}
    gone.clock = lambda: gone_clock['now']
    gone.handle(dict(type='disconnected', session=gone.session))
    assert gone.text_overflow_hold and '连接已断开' in str(gone.text_notice)
    assert '41' not in str(gone.text_notice)
    resumed_until = gone._text_guard_until
    other = peer('next', ['text-input-v1'], [])
    gone.sessions[other.peer_id] = other
    gone_clock['now'] = 100.3
    gone.begin(other, 'right', 0.5, keep_capture=True)
    # Re-entering keeps the original second. It does not start another one.
    assert gone.text_overflow_hold and gone._text_guard_until == resumed_until
    assert gone.swallow_cancelled_text('text') is True
    gone_clock['now'] = resumed_until
    assert gone.swallow_cancelled_text('text') is False and gone.text_notice == ''

    blocked = engine_for(tmp_path / 'blocked', ['text-input-v1'], [])
    blocked.receive(dict(type='blocked'), blocked.session)
    assert blocked.text_overflow_hold and '连接已断开' in str(blocked.text_notice)

    fresh = engine_for(tmp_path / 'begin', ['text-input-v1', 'multi-v1'], [])
    fresh.physical(dict(type='text', unit=HI, _injected=True))
    fresh.arm_text_cancel_guard('panic')
    nxt = peer('peer2', ['text-input-v1', 'multi-v1'], [])
    fresh.sessions[nxt.peer_id] = nxt
    fresh_until = fresh._text_guard_until
    fresh.begin(nxt, 'left', 0.25, keep_capture=True)
    assert fresh._text_high is None and fresh._text_cancel_low is False
    assert fresh.text_overflow_hold and fresh._text_guard_until == fresh_until

    raced = engine_for(tmp_path / 'race', ['text-input-v1'], [])
    raced.arm_text_cancel_guard('queue')
    stop = threading.Event()

    def hammer():
        while not stop.is_set():
            raced.swallow_cancelled_text('text')

    worker = threading.Thread(target=hammer)
    worker.start()
    nxt = peer('race', ['text-input-v1'], [])
    raced.begin(nxt, 'right', 0.5, keep_capture=True)
    stop.set()
    worker.join(2)
    assert not worker.is_alive()
    assert raced.text_overflow_hold
    assert raced.swallow_cancelled_text('text') is True


def test_resume_and_repeat_overflow_keep_the_original_deadline(tmp_path):
    """A cancel has one deadline. Resuming a share or overflowing again does not move it."""
    clock = {'now': 100.0}
    sent = []
    pair = engine_for(tmp_path / 'pair', ['text-input-v1'], sent)
    pair.clock = lambda: clock['now']
    pair.arm_text_cancel_guard('send')
    assert pair.swallow_cancelled_text('text', HI) is True
    assert pair._text_cancel_low is True and pair._text_guard_until == 101.0
    clock['now'] = 101.001
    assert pair.swallow_cancelled_text('text', LO) is False
    assert pair._text_guard_until == 0.0
    assert pair.take_cancelled_low(LO) == 'drop'
    assert pair.take_cancelled_up() == 'drop'

    clock = {'now': 200.0}
    sent.clear()
    same = engine_for(tmp_path / 'same', ['text-input-v1', 'multi-v1'], sent)
    same.clock = lambda: clock['now']
    same.arm_text_cancel_guard('queue')
    until = same._text_guard_until
    other = peer('c', ['text-input-v1', 'multi-v1'], sent)
    same.sessions[other.peer_id] = other
    clock['now'] = 200.3
    same.begin(same.session, 'right', 0.5)
    same.state = 'sending'
    assert same.text_overflow_hold and same._text_guard_until == until
    same.physical(dict(type='text', unit=0x61, _injected=True))
    clock['now'] = 200.3
    same.begin(other, 'left', 0.5)
    same.state = 'sending'
    same.physical(dict(type='text', unit=0x62, _injected=True))
    assert [item.get('unit') for item in sent if item.get('type') == 'text'] == []
    assert same._text_guard_until == until
    clock['now'] = until
    same.physical(dict(type='text', unit=0x63, _injected=True))
    assert [item.get('unit') for item in sent if item.get('type') == 'text'] == [0x63]

    clock = {'now': 300.0}
    stalled = engine_for(tmp_path / 'stall', ['text-input-v1'], [])
    stalled.clock = lambda: clock['now']
    assert stalled.arm_text_cancel_guard('queue') == 'new'
    assert stalled._text_guard_until == 301.0
    clock['now'] = 301.2
    stalled.state = 'sending'
    assert stalled.arm_text_cancel_guard('queue') == 'kept'
    assert stalled._text_guard_until == 301.0
    assert len(stalled.notices) == 1
    clock['now'] = 302.5
    assert stalled.arm_text_cancel_guard('pending') == 'kept'
    assert stalled._text_guard_until == 301.0
    stalled.input_epoch += 1
    clock['now'] = 310.0
    stalled.state = 'sending'
    assert stalled.arm_text_cancel_guard('send') == 'new'
    assert stalled._text_guard_until == 311.0

    clock = {'now': 400.0}
    screen = engine_for(tmp_path / 'peer-screen', ['text-input-v1', 'monitors-v1'], [])
    screen.clock = lambda: clock['now']
    screen.receive(dict(type='screen', screen=dict(w=800, h=600)), screen.session)
    assert screen.state == 'local' and screen.text_overflow_hold
    assert screen._text_guard_until == 401.0
    assert '屏幕' in str(screen.text_notice)
    clock['now'] = 400.4
    screen.receive(dict(type='screen', screen=dict(w=1024, h=768)), screen.session)
    assert screen._text_guard_until == 401.0
    assert len([item for item in screen.notices if item.get('type') == 'text_cancelled']) == 1
    assert screen.swallow_cancelled_text('text', 0x41) is True

    local, friend = 'a' * 64, 'b' * 64
    laid = engine_for(tmp_path / 'layout', ['text-input-v1', 'layout-v1'], [])
    laid.clock = lambda: clock['now']
    laid.local_id = local
    laid.session.peer_id = friend
    laid.sessions = {friend: laid.session}
    clock['now'] = 400.0

    def layout(revision, x):
        return dict(enabled=True, revision=revision, author=local, excluded=[], nodes={
            local: dict(x=0, y=0, w=800, h=600),
            friend: dict(x=x, y=0, w=800, h=600),
        })

    laid.apply_layout(layout(1, 800))
    assert laid.state == 'local' and laid.text_overflow_hold and laid._text_guard_until == 401.0
    clock['now'] = 400.2
    laid.apply_layout(layout(2, 1600))
    assert laid._text_guard_until == 401.0
    assert len([item for item in laid.notices if item.get('type') == 'text_cancelled']) == 1
    assert laid.swallow_cancelled_text('text', 0x42) is True
    clock['now'] = 401.0
    assert laid.swallow_cancelled_text('text', 0x43) is False


BOUNDARY = r'''
import ctypes, json, sys
from pathlib import Path

class FakeDLL:
    def __init__(self, name, **kwargs):
        self.name = name
    def __getattr__(self, attr):
        if attr.startswith("_"):
            raise AttributeError(attr)
        def fn(*args, **kwargs):
            if attr == "CallNextHookEx":
                return 0
            if attr == "SendInput":
                return 1
            return 0
        return fn

ctypes.WinDLL = FakeDLL
ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE
sys.path.insert(0, sys.argv[1])
import mouseshare.input.windows as native

class Shield:
    def set_enabled(self, enabled):
        pass

native.WindowsCursorShield = Shield
from mouseshare.config import Settings
from mouseshare.engine import Engine

HI, LO = 0xD83D, 0xDE00

class Rig:
    def __init__(self, features=("text-input-v1", "multi-v1"), n=1):
        self.t = [100.0]
        settings = Settings(Path(sys.argv[2]))
        settings.set(forward_injected=True)
        self.notices = []
        engine = Engine(settings, clock=lambda: self.t[0], auxiliary=lambda event: self.notices.append(dict(event)))
        backend = engine.backend = native.WindowsBackend(engine.enqueue)
        backend.running = True
        backend.bounds = lambda: (0, 0, 1920, 1080)
        backend.monitors = lambda: [dict(id="t", x=0, y=0, w=1920, h=1080, primary=True)]
        backend.move = lambda x, y: None
        backend.desktop_active = lambda: True
        backend.foreground_elevated = lambda: (False, "")
        backend.screen_info = lambda: dict(w=1920, h=1080)
        self.engine, self.backend = engine, backend
        self.fail_text = False
        self.peers = [self.make_peer(index, features) for index in range(n)]
        engine.session = self.peers[0]
        engine.sessions = {peer.peer_id: peer for peer in self.peers}
        engine.flow = "ab" * 16
        engine.state = "sending"
        engine.controller = True
        engine.peer_available = True
        backend.captured = True
        backend.configure(forward_injected=True)
    def make_peer(self, index, features):
        peer = type("S", (), {})()
        peer.peer_name = chr(ord("B") + index)
        peer.peer_id = format(index + 1, "064x")
        peer.peer_features = list(features)
        peer.peer_os = "Windows"
        peer.connected = True
        peer.wire = []
        def send(message, peer=peer):
            if self.fail_text and message.get("type") == "text":
                return False
            peer.wire.append(dict(message))
            return True
        peer.send = send
        return peer
    def key(self, vk, scan, down, flags):
        value = native.KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80), dwExtraInfo=0)
        return self.backend.key_proc(0, 0x0100 if down else 0x0101, ctypes.addressof(value))
    def text(self, unit):
        return [self.key(0xE7, unit, True, 0x10), self.key(0xE7, unit, False, 0x10)]
    def text_down(self, unit):
        return self.key(0xE7, unit, True, 0x10)
    def text_up(self, unit):
        return self.key(0xE7, unit, False, 0x10)
    def phys(self, vk, down, scan=0x1E):
        return self.key(vk, scan, down, 0)
    def inj(self, vk, down, scan=0x1C):
        return self.key(vk, scan, down, 0x10)
    def mouse(self, msg, flags=0):
        value = native.MouseHook(flags=flags, dwExtraInfo=0)
        value.pt.x = 5
        value.pt.y = 5
        return self.backend.mouse_proc(0, msg, ctypes.addressof(value))
    def drain(self):
        while self.engine.events:
            self.engine.handle(self.engine.events.popleft())
    def at(self, moment):
        self.t[0] = moment
    def units(self, index):
        return [item.get("unit") for item in self.peers[index].wire if item.get("type") == "text"]

def arm_send_fail(rig):
    rig.fail_text = True
    rig.text(0x41)
    rig.drain()
    rig.fail_text = False
    return rig.t[0]

def arm_queue(rig):
    for _ in range(2049):
        rig.engine.events.append(dict(type="move", dx=0, dy=0))
    rig.text(0x41)
    rig.drain()
    return rig.t[0]

out = {}
def pair_case(split):
    rig = Rig()
    start = arm_send_fail(rig)
    steps = [("Hd", lambda: rig.text_down(HI)), ("Hu", lambda: rig.text_up(HI)),
             ("Ld", lambda: rig.text_down(LO)), ("Lu", lambda: rig.text_up(LO))]
    armed = rig.engine._text_guard_until
    seen = []
    for index, (name, call) in enumerate(steps):
        rig.at(start + (0.999 if index < split else 1.001))
        seen.append([name, call()])
    return dict(seen=seen, armed=armed, wire=rig.units(0))

out["pairs"] = {name: pair_case(index) for index, name in enumerate(("before_Hd", "before_Hu", "before_Ld", "before_Lu"))}

rig = Rig()
rig.phys(0x41, True)
start = arm_send_fail(rig)
rig.at(start + 0.5)
out["repeat"] = dict(down=rig.phys(0x41, True), tail=rig.text(0x50), hold=rig.engine.text_overflow_hold)
out["repeat_until"] = rig.engine._text_guard_until
rig.at(start + 0.9)
out["trigger_up"] = dict(up=rig.phys(0x41, False), tail=rig.text(0x51), hold=rig.engine.text_overflow_hold)
rig.at(start + 0.95)
out["other_key"] = dict(down=rig.phys(0x42, True, 0x30), tail=rig.text(0x52), hold=rig.engine.text_overflow_hold)

rig = Rig()
start = arm_send_fail(rig)
rig.at(start + 0.2)
out["enter"] = dict(down=rig.inj(0x0D, True), tail=rig.text(0x53), hold=rig.engine.text_overflow_hold)
out["move"] = dict(event=rig.mouse(0x0200), tail=rig.text(0x54), hold=rig.engine.text_overflow_hold)
out["click"] = dict(event=rig.mouse(0x0201), tail=rig.text(0x55), hold=rig.engine.text_overflow_hold)

rig = Rig()
start = arm_send_fail(rig)
deadline = rig.engine._text_guard_until
rig.at(deadline - 0.001)
out["inside"] = rig.text(0x56)
out["deadline_unmoved"] = rig.engine._text_guard_until == deadline == start + 1.0
rig.at(deadline)
out["at_deadline"] = rig.text(0x57)

def resume(index):
    rig = Rig(n=2)
    start = arm_queue(rig)
    deadline = rig.engine._text_guard_until
    rig.at(start + 0.3)
    rig.engine.begin(rig.peers[index], "right", 0.5)
    rig.engine.state = "sending"
    rig.engine.session = rig.peers[index]
    tails = [rig.text(unit) for unit in (0x61, 0x62, 0x63)]
    rig.drain()
    kept = rig.engine._text_guard_until
    rig.at(deadline)
    late = rig.text(0x64)
    rig.drain()
    return dict(until=kept, deadline=deadline, tails=tails, late=late,
                wire_b=rig.units(0), wire_c=rig.units(1), notice=str(rig.engine.text_notice))

out["resume_b"] = resume(0)
out["resume_c"] = resume(1)

rig = Rig(n=2)
start = arm_queue(rig)
rig.at(start + 0.3)
rig.engine.begin(rig.peers[0], "right", 0.5)
rig.engine.state = "sending"
rig.phys(0x42, True, 0x30)
fresh = rig.text(0x65)
rig.drain()
out["new_key"] = dict(tail=fresh, hold=rig.engine.text_overflow_hold, wire=rig.units(0))

rig = Rig(features=("text-input-v1", "monitors-v1"))
rig.engine.receive(dict(type="screen", screen=dict(w=800, h=600)), rig.engine.session)
screen_until = rig.engine._text_guard_until
screen_tail = rig.text(0x66)
rig.at(rig.t[0] + 0.4)
rig.engine.state = "sending"
rig.engine.receive(dict(type="screen", screen=dict(w=1024, h=768)), rig.engine.session)
out["peer_screen"] = dict(state=rig.engine.state, hold=rig.engine.text_overflow_hold, until=rig.engine._text_guard_until,
                          first_until=screen_until, tail=screen_tail, wire=rig.units(0),
                          cancels=len([item for item in rig.notices if item.get("type") == "text_cancelled"]))

local, friend = "aa" * 32, "bb" * 32
rig = Rig(features=("text-input-v1", "layout-v1"))
rig.engine.local_id = local
rig.peers[0].peer_id = friend
rig.engine.sessions = {friend: rig.peers[0]}
def layout(revision, x):
    return dict(enabled=True, revision=revision, author=local, excluded=[], nodes={
        local: dict(x=0, y=0, w=800, h=600), friend: dict(x=x, y=0, w=800, h=600)})
rig.engine.apply_layout(layout(1, 800))
layout_until = rig.engine._text_guard_until
layout_tail = rig.text(0x67)
rig.at(100.2)
rig.engine.apply_layout(layout(2, 1600))
out["layout"] = dict(hold=rig.engine.text_overflow_hold, until=rig.engine._text_guard_until, first_until=layout_until,
                     tail=layout_tail, wire=rig.units(0),
                     cancels=len([item for item in rig.notices if item.get("type") == "text_cancelled"]))

rig = Rig()
engine = rig.engine
for _ in range(2049):
    engine.events.append(dict(type="move", dx=0, dy=0))
engine.enqueue(dict(type="key", key=4, down=True))
first_until = engine._text_guard_until
stall = []
for moment in (100.4, 101.2, 102.5):
    rig.at(moment)
    for _ in range(2049):
        engine.events.append(dict(type="move", dx=0, dy=0))
    engine.enqueue(dict(type="key", key=4, down=True))
    stall.append([moment, engine._text_guard_until, engine.text_overflow_hold])
out["stall"] = dict(first=first_until, later=stall, cancels=len([item for item in rig.notices if item.get("type") == "text_cancelled"]))
print(json.dumps(out))
'''


def test_hook_blocks_residual_text_across_deadline_and_peers(tmp_path):
    script = tmp_path / 'boundary.py'
    script.write_text(BOUNDARY, encoding='utf-8')
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['HOME'] = str(tmp_path / 'home')
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    completed = subprocess.run(
        [sys.executable, str(script), str(Path(__file__).resolve().parents[1]), str(tmp_path / 'diag')],
        check=False, capture_output=True, text=True, env=env)
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    pairs = out['pairs']
    assert pairs['before_Hd']['seen'] == [['Hd', 0], ['Hu', 0], ['Ld', 0], ['Lu', 0]]
    assert pairs['before_Hu']['seen'] == [['Hd', 1], ['Hu', 0], ['Ld', 1], ['Lu', 1]]
    assert pairs['before_Ld']['seen'] == [['Hd', 1], ['Hu', 1], ['Ld', 1], ['Lu', 1]]
    assert pairs['before_Lu']['seen'] == [['Hd', 1], ['Hu', 1], ['Ld', 1], ['Lu', 0]]
    assert all(case['armed'] == 101.0 and case['wire'] == [] for case in pairs.values())
    assert out['repeat'] == {'down': 0, 'tail': [1, 1], 'hold': True}
    assert out['trigger_up'] == {'up': 0, 'tail': [1, 1], 'hold': True}
    assert out['other_key'] == {'down': 0, 'tail': [0, 0], 'hold': False}
    assert out['repeat_until'] == 101.0
    assert out['enter']['down'] == 0 and out['enter']['tail'] == [1, 1] and out['enter']['hold'] is True
    assert out['move']['tail'] == [1, 1] and out['move']['hold'] is True
    assert out['click']['tail'] == [0, 0] and out['click']['hold'] is False
    assert out['inside'] == [1, 1] and out['at_deadline'] == [0, 0] and out['deadline_unmoved'] is True
    for label in ('resume_b', 'resume_c'):
        resumed = out[label]
        assert resumed['tails'] == [[1, 1], [1, 1], [1, 1]]
        assert resumed['late'] == [1, 1]
        assert resumed['until'] == resumed['deadline'] == 101.0
        assert 0x61 not in resumed['wire_b'] and 0x61 not in resumed['wire_c']
        assert 0x62 not in resumed['wire_b'] and 0x62 not in resumed['wire_c']
        assert 0x63 not in resumed['wire_b'] and 0x63 not in resumed['wire_c']
        assert '4F60' not in resumed['notice'] and 'D83D' not in resumed['notice'].upper()
    assert out['resume_b']['wire_b'] == [0x64] and out['resume_b']['wire_c'] == []
    assert out['resume_c']['wire_c'] == [0x64] and out['resume_c']['wire_b'] == []
    assert out['new_key']['hold'] is False and out['new_key']['tail'] == [1, 1]
    assert 0x65 in out['new_key']['wire']
    assert out['peer_screen']['hold'] is True and out['peer_screen']['first_until'] == 101.0
    assert out['peer_screen']['until'] == 101.0 and out['peer_screen']['tail'] == [1, 1]
    assert out['peer_screen']['wire'] == [] and out['peer_screen']['cancels'] == 1
    assert out['layout']['hold'] is True and out['layout']['first_until'] == 101.0
    assert out['layout']['until'] == 101.0 and out['layout']['tail'] == [1, 1]
    assert out['layout']['wire'] == [] and out['layout']['cancels'] == 1
    assert out['stall']['first'] == 101.0 and out['stall']['cancels'] == 1
    assert out['stall']['later'] == [[100.4, 101.0, True], [101.2, 101.0, False], [102.5, 101.0, False]]


def test_cancel_notice_does_not_cover_a_higher_priority_notice(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path)
    settings.set(language='zh_CN')
    window = MainWindow(settings, Identity(settings.directory), demo=True)
    base = dict(state='local', ready=True, connected=True, peer_name='Peer', peer_available=True,
                game=False, manual_game=False, auto_reason='', paused=False, error='',
                system_blocked=False, elevated=False, elevated_foreground='')
    cancel = '输入队列已满，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。这 1 秒内的语音听写也无法区分，会被一并丢掉；重新共享不另计时。'
    try:
        window.show_status(dict(base, text_notice=cancel))
        assert '输入队列已满' in window.notice_label.text()
        assert '语音听写' in window.notice_label.text() and '1 秒' in window.notice_label.text()
        window.show_status(dict(base, text_notice=''))
        assert '自动发现' in window.notice_label.text()
        window.show_status(dict(base, error='需要检查权限', text_notice=cancel))
        assert '输入队列已满' not in window.notice_label.text()
        window.show_status(dict(base, elevated_foreground='Game.exe', text_notice=cancel))
        assert '高权限' in window.notice_label.text()
        assert '输入队列已满' not in window.notice_label.text()
        window.show_status(dict(base, system_blocked=True, text_notice=cancel))
        assert '输入队列已满' not in window.notice_label.text()
    finally:
        window.shutdown()
        window.close()
        app.processEvents()


GUARD = r'''
import ctypes, json, os, sys
from pathlib import Path

class FakeDLL:
    def __init__(self, name, **kwargs):
        self.name = name
    def __getattr__(self, attr):
        if attr.startswith("_"):
            raise AttributeError(attr)
        def fn(*args, **kwargs):
            if attr == "CallNextHookEx":
                return 0
            if attr == "SendInput":
                return 1
            return 0
        return fn

ctypes.WinDLL = FakeDLL
ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE
sys.path.insert(0, sys.argv[1])
import mouseshare.input.windows as native

class Shield:
    def set_enabled(self, enabled):
        pass

native.WindowsCursorShield = Shield
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import MARKER
from mouseshare.macro_log import macro_log

clock = {"now": 500.0}
root = Path(sys.argv[2])
settings = Settings(root)
settings.set(forward_injected=True, macro_diagnostics=True)
sent = []
engine = Engine(settings, clock=lambda: clock["now"])
backend = engine.backend = native.WindowsBackend(engine.enqueue)
backend.running = True
backend.bounds = lambda: (0, 0, 1920, 1080)
backend.monitors = lambda: [dict(id="t", x=0, y=0, w=1920, h=1080, primary=True)]
backend.move = lambda x, y: None
engine.session = type("S", (), {})()
engine.session.peer_name = "B"
engine.session.peer_id = "b" * 64
engine.session.peer_features = ["text-input-v1", "multi-v1"]
engine.session.peer_os = "Windows"
engine.session.connected = True
def send(message):
    if message.get("type") == "text" and send.fail:
        return False
    sent.append(dict(message))
    return True
send.fail = False
engine.session.send = send
engine.sessions = {engine.session.peer_id: engine.session}
engine.flow = "ab" * 16
engine.state = "sending"
engine.controller = True
backend.captured = True
backend.configure(forward_injected=True, macro_diagnostics=True)
macro_log.configure(True, root, forward_injected=True)
macro_log.pending.clear()

def hook(vk, scan, down, flags=0x10, extra=0):
    value = native.KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80), dwExtraInfo=extra)
    return backend.key_proc(0, 0x0100 if down else 0x0101, ctypes.addressof(value))

def mouse(msg, injected=False):
    data = native.MouseHook()
    data.flags = 1 if injected else 0
    data.pt.x = 8
    data.pt.y = 8
    return backend.mouse_proc(0, msg, ctypes.addressof(data))

def drain():
    while engine.events:
        engine.handle(engine.events.popleft())

def text_overflow():
    for _ in range(2060):
        hook(0xE7, 0x4E00, True)
        hook(0xE7, 0x4E00, False)
    drain()

out = {}
text_overflow()
out["before_key_up"] = hook(0xE7, 0x41, True)
out["trigger_up"] = hook(0x41, 0x1E, False, flags=0)
out["after_key_up"] = hook(0xE7, 0x42, True)
out["hold_after_key_up"] = engine.text_overflow_hold
out["mouse_move"] = mouse(0x0200)
out["mouse_wheel"] = mouse(0x020A)
out["mouse_up"] = mouse(0x0202)
out["after_mouse"] = hook(0xE7, 0x43, True)
out["injected_key"] = hook(0x0D, 0x1C, True, flags=0x10)
out["after_injected_key"] = hook(0xE7, 0x44, True)
out["marker"] = hook(0xE7, 0x45, True, extra=MARKER)
deadline = engine._text_guard_until
clock["now"] = deadline - 0.05
out["inside_window"] = hook(0xE7, 0x46, True)
out["deadline_unchanged"] = engine._text_guard_until == deadline
clock["now"] = deadline
out["at_deadline"] = hook(0xE7, 0x47, True)
out["hold_at_deadline"] = engine.text_overflow_hold
out["notice_at_deadline"] = str(engine.text_notice)
macro_log.flush()
log = (root / "macro-diagnostics.log").read_text(encoding="utf-8")
rows = [json.loads(line) for line in log.splitlines() if line.strip()]
cancels = [row for row in rows if row.get("action") == "dropped_text_cancelled"]
out["cancel_logs"] = len(cancels)
out["cancel_reason"] = cancels[0].get("reason") if cancels else ""
out["log_has_unit"] = ("4E00" in log.upper()) or ("41" in log and "vk" in log.lower())
blob = json.dumps(cancels, ensure_ascii=False)
out["cancel_log_has_char"] = ("4E00" in blob.upper()) or ("乀" in blob)

# A resumed share keeps the remaining window and does not restart it.
clock["now"] = 800.0
engine.state = "sending"
backend.captured = True
send.fail = False
sent.clear()
text_overflow()
resumed_until = engine._text_guard_until
engine.begin(engine.session, "right", 0.5)
engine.state = "sending"
out["hold_after_begin"] = engine.text_overflow_hold
out["captured_after_begin"] = backend.captured
out["begin_did_not_restart"] = engine._text_guard_until == resumed_until == 801.0
out["new_share"] = hook(0xE7, 0x48, True)
drain()
out["new_share_units"] = [item.get("unit") for item in sent if item.get("type") == "text"]
sent.clear()
clock["now"] = resumed_until
out["after_deadline"] = hook(0xE7, 0x58, True)
drain()
out["after_deadline_units"] = [item.get("unit") for item in sent if item.get("type") == "text"]
out["hold_after_deadline"] = engine.text_overflow_hold

# Non-text queue overflow, pending key overflow, timeout, and a failed send.
def prime():
    sent.clear()
    engine.events.clear()
    engine.pending_events.clear()
    engine.state = "sending"
    engine.controller = True
    engine.flow = "cd" * 16
    backend.captured = True
    engine.text_overflow_hold = False
    engine._text_guard_until = 0.0
    clock["now"] = 900.0

prime()
for _ in range(2049):
    engine.enqueue(dict(type="key", key=4, down=True))
engine.enqueue(dict(type="key", key=4, down=False))
drain()
out["nontail"] = hook(0xE7, 0x49, True)
out["nontail_hold"] = engine.text_overflow_hold

prime()
engine.state = "pending"
engine.pending_since = clock["now"]
for _ in range(256):
    engine.physical(dict(type="key", key=4, down=True))
engine.physical(dict(type="key", key=5, down=True))
out["pending_tail"] = hook(0xE7, 0x4A, True)
out["pending_hold"] = engine.text_overflow_hold

prime()
engine.state = "pending"
engine.pending_since = clock["now"]
clock["now"] = 902.0
engine.tick()
out["timeout_tail"] = hook(0xE7, 0x4B, True)
out["timeout_hold"] = engine.text_overflow_hold

prime()
send.fail = True
out["fail_first"] = hook(0xE7, 0x4C, True)
drain()
out["fail_tail"] = hook(0xE7, 0x4D, True)
out["fail_hold"] = engine.text_overflow_hold
out["fail_units"] = [item.get("unit") for item in sent if item.get("type") == "text"]
print(json.dumps(out))
'''


def test_hook_keeps_the_macro_tail_and_then_releases_it(tmp_path):
    script = tmp_path / 'guard.py'
    script.write_text(GUARD, encoding='utf-8')
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['HOME'] = str(tmp_path / 'home')
    completed = subprocess.run(
        [sys.executable, str(script), str(Path(__file__).resolve().parents[1]), str(tmp_path / 'diag')],
        check=False, capture_output=True, text=True, env=env)
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    assert out['before_key_up'] == 1 and out['trigger_up'] == 0 and out['after_key_up'] == 1
    assert out['hold_after_key_up'] is True
    assert out['after_mouse'] == 1 and out['after_injected_key'] == 1
    assert out['injected_key'] == 0
    assert out['marker'] == 0
    assert out['inside_window'] == 1 and out['deadline_unchanged'] is True
    assert out['at_deadline'] == 0 and out['hold_at_deadline'] is False
    assert out['notice_at_deadline'] == ''
    assert out['cancel_logs'] == 1 and out['cancel_reason'] == 'queue'
    assert out['cancel_log_has_char'] is False
    assert out['hold_after_begin'] is True and out['captured_after_begin'] is True
    assert out['begin_did_not_restart'] is True
    assert out['new_share'] == 1
    assert 0x48 not in out['new_share_units']
    assert out['after_deadline'] == 1 and out['hold_after_deadline'] is False
    assert out['after_deadline_units'] == [0x58]
    assert out['nontail'] == 1 and out['nontail_hold'] is True
    assert out['pending_tail'] == 1 and out['pending_hold'] is True
    assert out['timeout_tail'] == 1 and out['timeout_hold'] is True
    assert out['fail_first'] == 1 and out['fail_tail'] == 1 and out['fail_hold'] is True
    assert out['fail_units'] == []
