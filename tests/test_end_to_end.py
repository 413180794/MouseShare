"""Exercise two real TLS engines with simulated native devices, including a mid-session game lock."""
import ctypes
import time
from unittest.mock import Mock

import pytest

from mouseshare import __version__
from mouseshare.config import Settings
from mouseshare.engine import Engine
from mouseshare.input.base import NullBackend
from mouseshare.network import Network
from mouseshare.security import Identity


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Input handoff timed out")


def make_node(path, name, side):
    settings = Settings(path)
    settings.set(name=name, side=side)
    identity = Identity(settings.directory)
    engine = Engine(settings)
    engine.backend = NullBackend(engine.enqueue)
    engine.backend.running = True
    network = Network(identity, settings, lambda s: s.approve(True),
                      lambda s: engine.enqueue({"type": "connected", "session": s}),
                      lambda s, m: engine.enqueue({"type": "network", "session": s, "message": m}),
                      lambda s, m: engine.enqueue({"type": "disconnected", "session": s}),
                      port=0, bind_host="127.0.0.1")
    engine.start()
    network.start()
    return engine, network


def test_tls_remote_actions_only_use_receiver_bindings(tmp_path, monkeypatch):
    source, a = make_node(tmp_path / "a", "Source", "right")
    target, b = make_node(tmp_path / "b", "Receiver", "left")
    monkeypatch.setattr(target.backend, "is_elevated", lambda: True)
    monkeypatch.setattr("mouseshare.remote_actions.is_elevated", lambda: False)
    launch = Mock()
    monkeypatch.setattr("mouseshare.remote_actions._launch", launch)
    try:
        a.connect("127.0.0.1", b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        assert source.session.peer_version == target.session.peer_version == __version__
        target.settings.set(remote_actions_enabled=True, remote_actions=[
            dict(id="receiver", enabled=True, peer_id=a.identity.id, trigger=dict(kind="key", hid=66),
                 action_type="open_url", target="https://example.org")])
        source.enqueue(dict(type="move", x=1919, y=500, dx=5, dy=0))
        wait_for(lambda: source.state == "sending" and target.state == "receiving")
        target.backend.key = Mock(wraps=target.backend.key)
        for down in (True, True, False):
            source.enqueue(dict(type="key", key=66, down=down))
        source.enqueue(dict(type="key", key=4, down=True))
        wait_for(lambda: launch.called and target.backend.injected_keys == {4})
        launch.assert_called_once_with("open_url", "https://example.org")
        target.backend.key.assert_called_once_with(4, True)
        source.command("panic")
        wait_for(lambda: target.state == "local" and not target.backend.injected_keys)
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()


@pytest.mark.parametrize("vk,scan,flags,prefix", [
    (0xA5, 0x38, 0x21, None),  # VK_RMENU, LLKHF_EXTENDED
    (0xA5, 0, 0x10, None),  # Software macro without a scan code or extended flag
    (0x12, 0xE038, 0, None),  # VK_MENU with extended scan
    (0xA5, 0x38, 0, (0xA2, 0x21D, 0)),  # AltGr, missing extended flag
    (0xA5, 0xE038, 1, (0x11, 0xE21D, 0x10)),
])
def test_windows_ralt_hook_to_elevated_receiver_tls(tmp_path, monkeypatch, windows_hooks,
                                                    vk, scan, flags, prefix):
    source, a = make_node(tmp_path / "a", "Source", "right")
    target, b = make_node(tmp_path / "b", "Receiver", "left")
    target.backend.is_elevated = lambda: True
    launch = Mock()
    monkeypatch.setattr("mouseshare.remote_actions.is_elevated", lambda: False)
    monkeypatch.setattr("mouseshare.remote_actions._launch", launch)
    # Feed real low-level hook callbacks into the TLS engine, with no OS hooks installed.
    hooks = windows_hooks.WindowsBackend(source.enqueue)
    hooks.captured = True
    hooks.configure(forward_injected=bool(flags & 0x10 or prefix and prefix[2]), passthrough_triggers=["LWin"])

    def key(vk, scan, flags, down):
        data = windows_hooks.KeyHook(vkCode=vk, scanCode=scan, flags=flags | (0 if down else 0x80))
        assert hooks.key_proc(0, 0x0104 if down else 0x0105, ctypes.addressof(data)) == 1

    try:
        a.connect("127.0.0.1", b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        target.settings.set(remote_actions_enabled=True, remote_actions=[
            dict(id="ralt", enabled=True, peer_id=a.identity.id,
                 trigger=dict(kind="key", hid=230, modifiers=[]),
                 action_type="open_url", target="https://example.org")])
        source.enqueue(dict(type="move", x=1919, y=500, dx=5, dy=0))
        wait_for(lambda: source.state == "sending" and target.state == "receiving")
        target.backend.key = Mock(wraps=target.backend.key)
        if prefix:
            key(*prefix, True)
        key(vk, scan, flags, True)
        key(vk, scan, flags, True)
        if prefix:
            windows_hooks.U.GetAsyncKeyState.side_effect = lambda k: 0x8000 if k in (0xA2, 0xA5) else 0
            assert hooks.active_modifiers() == [230]
            key(*prefix, False)
        key(vk, scan, flags, False)
        assert not hooks.keys
        # A real Ctrl must still prevent the single-key match and reach the receiver.
        key(0xA2, 0x1D, 0, True)
        key(vk, scan, flags, True)
        key(vk, scan, flags, False)
        key(0xA2, 0x1D, 0, False)
        wait_for(lambda: launch.called and target.backend.key.call_count >= 4)
        launch.assert_called_once_with("open_url", "https://example.org")
        assert [c.args for c in target.backend.key.call_args_list] == [
            (224, True), (230, True), (230, False), (224, False)]
        assert not target.remote_actions.remote_pressed_hids
        assert not target.backend.injected_keys
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()


@pytest.mark.parametrize("local_macro", [False, True])
def test_altgr_prefix_stays_local_across_capture_or_macro_passthrough(windows_hooks, local_macro):
    emit = Mock()
    hooks = windows_hooks.WindowsBackend(emit)
    hooks.configure(forward_injected=local_macro, passthrough_triggers=["RAlt"])
    hooks.captured = local_macro
    data = windows_hooks.KeyHook(vkCode=0xA2, scanCode=0x21D)
    assert hooks.key_proc(0, 0x0100, ctypes.addressof(data)) == 0
    hooks.captured = True
    windows_hooks.U.GetAsyncKeyState.side_effect = lambda k: 0x8000 if k == 0xA2 else 0
    assert hooks.active_modifiers() == []
    data.flags = 0x80
    assert hooks.key_proc(0, 0x0101, ctypes.addressof(data)) == 0
    assert not hooks._altgr_passthrough_ctrl and not hooks.keys
    emit.assert_not_called()


def test_injected_right_alt_with_physical_payload_does_not_leave_phantom_alt(windows_hooks):
    events = []
    hooks = windows_hooks.WindowsBackend(events.append)
    hooks.configure(forward_injected=True)
    hooks.captured = True
    windows_hooks.U.GetAsyncKeyState.return_value = 0  # Suppressed key never reached the OS.
    for vk, scan, flags in [(0xA5, 0, 0x10), (0x78, 0x43, 0x20), (0x78, 0x43, 0xA0),
                            (0xA5, 0, 0x90), (0xA5, 0, 0x10), (0xA5, 0, 0x90)]:
        data = windows_hooks.KeyHook(vkCode=vk, scanCode=scan, flags=flags)
        assert hooks.key_proc(0, 0x0105 if flags & 0x80 else 0x0104, ctypes.addressof(data)) == 1
    assert [e["key"] for e in events] == [230, 66, 66, 230, 230, 230]
    assert not hooks.keys and not hooks.forwarded_keys and not hooks.alt_resyncs


def test_ignored_macro_alt_does_not_resync_as_physical_alt(windows_hooks):
    events = []
    hooks = windows_hooks.WindowsBackend(events.append)
    hooks.captured = True
    windows_hooks.U.GetAsyncKeyState.side_effect = lambda vk: 0x8000 if vk == 0xA5 else 0
    for vk, scan, flags in [(0xA5, 0, 0x10), (0x78, 0x43, 0x20), (0x78, 0x43, 0xA0), (0xA5, 0, 0x90)]:
        data = windows_hooks.KeyHook(vkCode=vk, scanCode=scan, flags=flags)
        assert hooks.key_proc(0, 0x0105 if flags & 0x80 else 0x0104, ctypes.addressof(data)) == int(vk == 0x78)
        if flags == 0x10:
            assert not hooks.active_modifiers()
    assert [e["key"] for e in events] == [66, 66]
    assert not hooks.keys and not hooks.alt_resyncs
    # Missing physical Alt presses are still repaired after the ignored pair.
    data = windows_hooks.KeyHook(vkCode=0x78, scanCode=0x43, flags=0x20)
    hooks.key_proc(0, 0x0104, ctypes.addressof(data))
    assert [e["key"] for e in events[-2:]] == [230, 66]


def test_two_engines_route_input_and_revoke_on_game_mode(tmp_path):
    source, a = make_node(tmp_path / "a", "Windows", "right")
    target, b = make_node(tmp_path / "b", "Mac", "left")
    try:
        a.connect("127.0.0.1", b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        source.enqueue({"type": "move", "x": 1919, "y": 500, "dx": 5, "dy": 0})
        wait_for(lambda: source.state == "sending" and target.state == "receiving")
        source.enqueue({"type": "key", "key": 225, "down": True})
        source.enqueue({"type": "button", "button": 1, "down": True})
        wait_for(lambda: target.backend.injected_keys == {225} and target.backend.injected_buttons == {1})
        assert not source.backend.injected_keys
        target.command("game")
        wait_for(lambda: source.state == target.state == "local" and not source.peer_available)
        assert target.game and not target.backend.injected_keys and not target.backend.injected_buttons
        assert not source.backend.captured
        target.command("game")
        wait_for(lambda: source.peer_available)
        source.backend.physical({"type": "key", "key": 225, "down": False})
        source.backend.physical({"type": "button", "button": 1, "down": False})
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()



def test_receiving_keyboard_and_remote_pointer_share_one_tls_flow(tmp_path):
    source, a = make_node(tmp_path/'source', 'Windows', 'right')
    target, b = make_node(tmp_path/'target', 'Mac', 'left')
    target.backend.local_keyboard_reclaims = False
    try:
        a.connect('127.0.0.1', b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        source.enqueue(dict(type='move', x=1919, y=500, dx=8, dy=0))
        wait_for(lambda: source.state == 'sending' and target.state == 'receiving')
        flow = source.flow
        # Hold a local modifier while moving the remote pointer against the return edge.
        assert not target.backend.physical(dict(type='key', key=225, down=True))
        source.enqueue(dict(type='move', x=0, y=0, dx=-40, dy=0))
        source.enqueue(dict(type='button', button=1, down=True))
        wait_for(lambda: target.backend.injected_buttons == {1})
        assert source.flow == target.flow == flow and target.remote_position[0] == 0
        assert source.backend.captured and not source.backend.injected_keys
        source.enqueue(dict(type='button', button=1, down=False))
        wait_for(lambda: not target.backend.injected_buttons)
        assert not target.backend.physical(dict(type='key', key=225, down=False))
        source.enqueue(dict(type='move', x=0, y=0, dx=-1, dy=0))
        wait_for(lambda: source.state == target.state == 'local')
        assert not source.backend.captured and not target.backend.keys
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()


def test_fast_repeated_tls_handoffs_keep_correct_entry_and_release_every_cycle(tmp_path):
    source, a = make_node(tmp_path/'a', 'Source', 'right')
    target, b = make_node(tmp_path/'b', 'Target', 'left')
    moves = []
    target.backend.move = lambda x, y: moves.append((x, y))
    try:
        a.connect('127.0.0.1', b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        for _ in range(25):
            moves.clear()
            source.enqueue(dict(type='move', x=1919, y=500, dx=8, dy=0))
            wait_for(lambda: source.state == 'sending' and target.state == 'receiving')
            assert moves and moves[0][0] == 8
            source.enqueue(dict(type='move', x=0, y=0, dx=48, dy=0))
            wait_for(lambda: target.remote_position[0] > 30)
            source.enqueue(dict(type='move', x=0, y=0, dx=-128, dy=0))
            wait_for(lambda: source.state == target.state == 'local' and not source.flow)
            assert not source.backend.captured and not target.backend.captured
            assert not target.backend.injected_keys and not target.backend.injected_buttons
        assert source.handoff_attempts == 25 and source.handoff_timeouts == 0
        assert len(source.handoff_durations) == 25
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()


def test_windows_ctrl_hold_and_double_tap_share_one_tls_flow(tmp_path, monkeypatch):
    source, a = make_node(tmp_path/'windows', 'Windows', 'right')
    target, b = make_node(tmp_path/'mac', 'Mac', 'left')
    observed = []
    inject = target.backend.key

    def record(key, down):
        inject(key, down)
        observed.append((key, down))

    monkeypatch.setattr(target.backend, 'key', record)
    try:
        a.connect('127.0.0.1', b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        source.enqueue(dict(type='move', x=1919, y=500, dx=5, dy=0))
        wait_for(lambda: source.state == 'sending' and target.state == 'receiving')
        flow = source.flow
        for ctrl in (224, 228):
            for down in (True, True, True):
                assert source.backend.physical(dict(type='key', key=ctrl, down=down))
            wait_for(lambda: target.backend.injected_keys == {ctrl})
            source.backend.physical(dict(type='move', x=0, y=0, dx=-40, dy=0))
            wait_for(lambda: target.remote_position[0] == 0)
            for down in (False, True, False, True, False):
                assert source.backend.physical(dict(type='key', key=ctrl, down=down))
        expected = [(ctrl, down) for ctrl in (224, 228) for down in (True, False) * 3]
        wait_for(lambda: len(observed) >= len(expected))
        assert observed == expected and not target.backend.injected_keys
        assert source.state == 'sending' and target.state == 'receiving'
        assert source.backend.captured and source.flow == target.flow == flow
        source.enqueue(dict(type='move', x=0, y=0, dx=-1, dy=0))
        wait_for(lambda: source.state == target.state == 'local')
        assert not source.backend.captured and source.handoff_attempts == 1
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()
