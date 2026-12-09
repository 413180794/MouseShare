import pytest

from mouseshare.config import Settings
from mouseshare.engine import Engine, entry_point
from mouseshare.input.base import NullBackend


class FakeBackend(NullBackend):
    def __init__(self):
        super().__init__(lambda event: True)
        self.running = True
        self.moves = []
        self.process = ""
        self.fullscreen = False

    def move(self, x, y):
        self.moves.append((x, y))

    def foreground(self):
        return self.process, self.fullscreen


class FakeSession:
    peer_name = "Peer"

    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return True


def setup(tmp_path):
    settings = Settings(tmp_path)
    now = [100.0]
    engine = Engine(settings, clock=lambda: now[0])
    engine.backend = FakeBackend()
    engine.session = FakeSession()
    engine.peer_available = True
    return engine, now


def hit_edge(engine, now):
    engine.physical({"type": "move", "x": 1919, "y": 500, "dx": 10, "dy": 0})
    now[0] += 0.2
    engine.tick()


def test_handoff_waits_for_ack_then_routes_and_returns(tmp_path):
    engine, now = setup(tmp_path)
    hit_edge(engine, now)
    assert engine.state == "pending" and engine.backend.captured
    engine.physical({"type": "key", "key": 4, "down": True})
    assert engine.session.messages[-1]["type"] == "enter"
    engine.receive({"type": "entered"})
    assert engine.state == "sending"
    assert engine.session.messages[-1] == {"type": "key", "key": 4, "down": True}
    engine.receive({"type": "return"})
    assert engine.state == "local" and not engine.backend.captured
    assert engine.backend.moves[-1] == pytest.approx((1911, 500))


def test_keyboard_only_switch_establishes_ownership_and_reclaims_safely(tmp_path):
    engine, now = setup(tmp_path)
    engine.backend.keys = {224, 226, 44}
    engine.handle_command(dict(action='switch_peer'))
    assert engine.state == 'pending' and engine.backend.captured
    engine.receive(dict(type='entered'))
    engine.physical(dict(type='key', key=4, down=True))
    engine.physical(dict(type='key', key=4, down=False))
    assert engine.session.messages[-2:] == [dict(type='key', key=4, down=True), dict(type='key', key=4, down=False)]
    engine.handle_command(dict(action='switch_peer'))
    assert engine.state == 'local' and not engine.backend.captured
    engine.manual_game = True
    engine.handle_command(dict(action='switch_peer'))
    assert engine.state == 'local'


@pytest.mark.parametrize("side,position", [
    ("right", (1919, 300)), ("left", (0, 300)),
    ("bottom", (700, 1079)), ("top", (700, 0)),
])
def test_fast_pending_motion_does_not_skip_target_entry_edge(tmp_path, side, position):
    source, now = setup(tmp_path / "source")
    target, _ = setup(tmp_path / "target")
    source.settings.set(side=side)
    target.backend.bounds = lambda: (100, 50, 2560, 1440)
    dx, dy = {'left': (-800, 0), 'right': (800, 0), 'top': (0, -600), 'bottom': (0, 600)}[side]
    source.physical({"type": "move", "x": position[0], "y": position[1], "dx": dx, "dy": dy})
    now[0] += 0.2
    source.tick()
    target.receive(source.session.messages[-1])
    entry = target.remote_position
    # High polling rates and a delayed ownership ACK must not replay a burst
    # that transports the target cursor halfway across its screen on entry.
    for _ in range(30):
        source.physical({"type": "move", "x": position[0], "y": position[1], "dx": 900, "dy": 700})
    source.physical({"type": "key", "key": 4, "down": True})
    source.physical({"type": "key", "key": 4, "down": False})
    before = len(source.session.messages)
    source.receive({"type": "entered"})
    for message in source.session.messages[before:]:
        target.receive(message)
    assert target.backend.moves == [entry]
    assert not target.backend.injected_keys
    assert [m["down"] for m in source.session.messages[before:]] == [True, False]
    # Fresh movement after the ACK still follows the user's chosen sensitivity.
    target.settings.set(sensitivity=1.5)
    dx, dy = (-6 if side == "left" else 6), (-4 if side == "top" else 4)
    source.physical({"type": "move", "x": 960, "y": 540, "dx": dx, "dy": dy})
    target.receive(source.session.messages[-1])
    assert target.remote_position == (entry[0] + dx * 1.5, entry[1] + dy * 1.5)


def test_game_mode_blocks_both_directions_and_releases_modifiers(tmp_path):
    engine, now = setup(tmp_path)
    engine.receive({"type": "enter", "edge": "left", "position": 0.5})
    engine.receive({"type": "key", "key": 225, "down": True})
    engine.receive({"type": "button", "button": 1, "down": True})
    assert engine.backend.injected_keys == {225}
    engine.handle_command({"action": "game"})
    assert engine.state == "local" and engine.game
    assert not engine.backend.injected_keys and not engine.backend.injected_buttons
    hit_edge(engine, now)
    assert engine.state == "local"
    engine.receive({"type": "enter", "edge": "left", "position": 0.5})
    assert engine.state == "local"


def test_auto_fullscreen_and_game_process(tmp_path):
    engine, now = setup(tmp_path)
    engine.backend.fullscreen = True
    engine.tick()
    assert engine.game
    engine.backend.fullscreen = False
    now[0] += 1
    engine.tick()
    assert not engine.game
    engine.backend.process = "LEAGUE OF LEGENDS.EXE"
    now[0] += 1
    engine.tick()
    assert engine.game


def test_held_input_blocks_switch_and_release_needs_fresh_outward_movement(tmp_path):
    engine, now = setup(tmp_path)
    engine.backend.keys.add(225)
    hit_edge(engine, now)
    assert engine.state == "local"
    engine.backend.keys.clear()
    engine.backend.buttons.add(1)
    engine.tick()
    assert engine.state == "local"
    engine.backend.buttons.clear()
    engine.release()
    engine.tick()
    assert engine.state == "local"
    hit_edge(engine, now)
    assert engine.state == 'pending'


def test_disconnect_cleans_up_receiving_and_pending_timeout(tmp_path):
    engine, now = setup(tmp_path)
    engine.receive({"type": "enter", "edge": "right", "position": 0.5})
    engine.receive({"type": "key", "key": 224, "down": True})
    engine.handle({"type": "disconnected", "session": engine.session})
    assert engine.session is None and not engine.backend.injected_keys
    engine.session = FakeSession()
    engine.peer_available = True
    now[0] += 2
    hit_edge(engine, now)
    assert engine.state == "pending"
    now[0] += 2
    engine.tick()
    assert engine.state == "local" and not engine.backend.captured


def test_receiver_return_edge_and_local_takeover(tmp_path):
    engine, now = setup(tmp_path)
    engine.receive({"type": "enter", "edge": "right", "position": 0.5})
    assert engine.state == "receiving"
    now[0] += 1
    engine.remote_move(-100, 0)
    now[0] += 0.1
    engine.remote_move(-10, 0)
    assert engine.state == "local"
    assert {"type": "return", "position": 0.5} in engine.session.messages
    engine.receive({"type": "enter", "edge": "right", "position": 0.5})
    engine.physical({"type": "key", "key": 4, "down": True})
    assert engine.state == "local"


@pytest.mark.parametrize('state', ['receiving', 'standby'])
@pytest.mark.parametrize('event', [
    dict(type='move', x=1919, y=500, dx=0, dy=0),
    dict(type='scroll', dx=0, dy=0),
    dict(type='button', button=1, down=False),
    dict(type='key', key=4, down=False),
])
def test_idle_samples_and_trailing_releases_keep_flow(tmp_path, state, event):
    engine, _ = setup(tmp_path)
    engine.receive(dict(type='enter', edge='left', position=.5))
    if state == 'standby':
        engine.receive(dict(type='standby'))
    engine.physical(event)
    assert engine.state == state
    assert engine.session.messages == [dict(type='entered')]


@pytest.mark.parametrize('event', [
    dict(type='move', x=1919, y=500, dx=5, dy=0),
    dict(type='button', button=1, down=True),
    dict(type='scroll', dx=0, dy=-1),
])
def test_pointer_takeover_requires_new_event_for_reverse_handoff(tmp_path, event):
    engine, _ = setup(tmp_path)
    engine.receive(dict(type='enter', edge='left', position=.5))
    engine.peer_available = True
    engine.physical(event)
    assert engine.state == 'local'
    assert engine.session.messages == [dict(type='entered'), dict(type='release')]
    engine.physical(dict(type='move', x=1919, y=500, dx=3, dy=0))
    assert engine.state == 'pending'


def test_ordinary_foreground_change_keeps_control_until_game_protection(tmp_path):
    engine, now = setup(tmp_path)
    hit_edge(engine, now)
    engine.receive(dict(type='entered'))
    for process in ('notepad.exe', 'explorer.exe'):
        engine.backend.process = process
        now[0] += 1
        engine.tick()
        assert engine.state == 'sending' and engine.backend.captured
    engine.backend.fullscreen = True
    now[0] += 1
    engine.tick()
    assert engine.game and engine.state == 'local' and not engine.backend.captured


def test_unused_connection_closing_for_same_peer_preserves_active_session(tmp_path):
    engine, now = setup(tmp_path)
    active = engine.session
    active.peer_id = 'b' * 64
    active.peer_features = ['multi-v1']
    engine.sessions[active.peer_id] = active
    hit_edge(engine, now)
    engine.receive(dict(type='entered', flow=engine.flow))
    other = FakeSession()
    other.peer_id = active.peer_id
    engine.handle(dict(type='disconnected', session=other))
    assert engine.state == 'sending' and engine.backend.captured
    assert engine.session is active and engine.sessions[active.peer_id] is active
    engine.handle(dict(type='disconnected', session=active))
    assert engine.state == 'local' and not engine.backend.captured


def test_simultaneous_enter_returns_to_local(tmp_path):
    engine, now = setup(tmp_path)
    hit_edge(engine, now)
    engine.receive({"type": "enter", "edge": "left", "position": 0.5})
    assert engine.state == "local" and not engine.backend.captured


def test_modifier_swap_and_release(tmp_path):
    engine, now = setup(tmp_path)
    engine.settings.set(swap_ctrl_meta=True)
    engine.receive({"type": "enter", "edge": "right", "position": 0.5})
    engine.receive({"type": "key", "key": 224, "down": True})
    assert engine.backend.injected_keys == {227}
    engine.release()
    assert not engine.backend.injected_keys


def test_hotkeys_are_local_and_not_forwarded():
    events = []
    backend = NullBackend(events.append)
    backend.captured = True
    for key in [224, 226, 41]:
        backend.physical({"type": "key", "key": key, "down": True})
    assert not backend.captured
    assert events[-1] == {"type": "command", "action": "panic"}


def test_locked_desktop_revokes_input_and_blocks_handoff(tmp_path):
    engine, now = setup(tmp_path)
    engine.receive({"type": "enter", "edge": "right", "position": 0.5})
    engine.receive({"type": "key", "key": 225, "down": True})
    engine.backend.desktop_active = lambda: False
    engine.tick()
    assert engine.system_blocked and engine.state == "local"
    assert not engine.backend.injected_keys and not engine.available
    hit_edge(engine, now)
    assert engine.state == "local"
    engine.backend.desktop_active = lambda: True
    now[0] += 1
    engine.tick()
    assert not engine.system_blocked and engine.available


@pytest.mark.parametrize("side", ["left", "right", "top", "bottom"])
@pytest.mark.parametrize("finish", ["return", "panic", "disconnected", "timeout"])
def test_source_returns_to_edge_with_mapped_position(tmp_path, side, finish):
    source, now = setup(tmp_path / "source")
    target, target_now = setup(tmp_path / "target")
    bounds = (100, 50, 2560, 1440)
    source.backend.bounds = lambda: bounds
    source.settings.set(side=side)
    target.backend.bounds = lambda: (-200, 70, 1920, 1080)
    position = entry_point(side, 0.25, bounds, inset=0)
    dx, dy = {'left': (-10, 0), 'right': (10, 0), 'top': (0, -10), 'bottom': (0, 10)}[side]
    source.physical({"type": "move", "x": position[0], "y": position[1], "dx": dx, "dy": dy})
    now[0] += 0.2
    source.tick()
    assert source.state == "pending" and source.backend.moves == []
    target.receive(source.session.messages[-1])
    if finish != "timeout":
        source.receive({"type": "entered"})
    ratio = 0.25
    if finish == "return":
        # Return at a different height/width from the original handoff. The
        # target's normalized position must map back across unequal screens.
        target.remote_position = entry_point(target.incoming_edge, 0.8, target.backend.bounds(), inset=0)
        target_now[0] += 1
        dx, dy = {"left": (10, 0), "right": (-10, 0),
                  "top": (0, 10), "bottom": (0, -10)}[side]
        target.remote_move(dx, dy)
        target_now[0] += 0.1
        target.remote_move(dx, dy)
        source.receive(target.session.messages[-1])
        ratio = 0.8
    elif finish == "panic":
        source.handle_command({"action": "panic"})
    elif finish == "disconnected":
        source.handle({"type": "disconnected", "session": source.session})
    else:
        now[0] += 2
        source.tick()
    assert source.state == "local" and not source.backend.captured
    assert source.backend.moves == [pytest.approx(entry_point(side, ratio, bounds))]



def test_two_monitor_source_enters_peer_and_returns_to_correct_physical_display(tmp_path):
    from types import SimpleNamespace
    from test_displays import dual
    from mouseshare.topology import Rect
    source, now = setup(tmp_path/'source')
    target, target_now = setup(tmp_path/'target')
    a, b = 'a'*64, 'b'*64
    source.local_id, target.local_id = a, b
    source.backend.monitors = lambda: dual()['monitors']
    source.backend.bounds = lambda: (-1920, 0, 3840, 1080)
    layout = dict(enabled=True, revision=1, author=a,
                  nodes={a: Rect(0, 0, 640, 180).data(), b: Rect(640, 0, 320, 180).data()})
    for engine, own, peer, screen in [(source, a, b, target.backend.screen_info()),
                                       (target, b, a, source.backend.screen_info())]:
        engine.settings.set(desktop_layout=layout)
        engine.session = SimpleNamespace(peer_id=peer, peer_name=peer[:1], peer_screen=screen,
                                          peer_features=['multi-v1', 'layout-v1', 'monitors-v1'], messages=[])
        engine.session.send = lambda message, session=engine.session: session.messages.append(message) or True
        engine.sessions = {peer: engine.session}
        engine.availability = {peer: True}
    source.physical(dict(type='move', x=1919, y=700, dx=20, dy=0))
    now[0] += .2
    source.tick()
    enter = next(m for m in reversed(source.session.messages) if m['type'] == 'enter')
    target.receive(enter)
    source.receive(target.session.messages[-1])
    assert source.state == 'sending' and target.state == 'receiving'
    assert target.backend.moves[-1] == pytest.approx((8, 700))
    target.remote_position = (0, 300)
    target_now[0] += 1
    target.remote_move(-10, 0)
    target_now[0] += .1
    target.remote_move(-10, 0)
    route = target.session.messages[-1]
    assert route['type'] == 'route' and route['target'] == a
    source.receive(route)
    assert source.state == 'local' and source.backend.moves[-1] == pytest.approx((1911, 300))


def test_legacy_pair_never_hands_off_at_internal_monitor_border(tmp_path):
    from test_displays import dual
    engine, now = setup(tmp_path)
    engine.backend.monitors = lambda: dual()['monitors']
    engine.backend.bounds = lambda: (-1920, 0, 3840, 1080)
    engine.physical(dict(type='move', x=-1, y=700, dx=10, dy=0))
    now[0] += .2
    engine.tick()
    assert engine.state == 'local'
    engine.physical(dict(type='move', x=1919, y=700, dx=10, dy=0))
    now[0] += .2
    engine.tick()
    assert engine.state == 'pending'


@pytest.mark.parametrize('kind', ['key', 'button'])
def test_released_input_allows_immediate_crossing_without_leaving_edge(tmp_path, kind):
    engine, now = setup(tmp_path)
    move = dict(type='move', x=1919, y=500, dx=10, dy=0)
    field, value = ('key', 4) if kind == 'key' else ('button', 1)
    held = engine.backend.keys if kind == 'key' else engine.backend.buttons
    held.add(value)
    engine.physical(move)
    assert engine.state == 'local'
    engine.physical(dict(type=kind, **{field: value}, down=True))
    held.discard(value)
    engine.physical(dict(type=kind, **{field: value}, down=False))
    engine.physical(move)
    now[0] += .2
    engine.tick()
    assert engine.state == 'pending' and engine.backend.captured


@pytest.mark.parametrize('y', [0, 1079])
def test_return_rearms_while_moving_along_unconnected_top_or_bottom_edge(tmp_path, y):
    from mouseshare.topology import Rect
    engine, now = setup(tmp_path)
    a, b = 'a'*64, 'b'*64
    engine.local_id = a
    engine.session.peer_id = b
    engine.settings.set(desktop_layout=dict(enabled=True, revision=1, author=a,
        nodes={a: Rect(0, 0, 320, 180).data(), b: Rect(320, 0, 320, 180).data()}))
    hit_edge(engine, now)
    engine.receive(dict(type='entered'))
    engine.receive(dict(type='return'))
    now[0] += 1
    engine.physical(dict(type='move', x=900, y=y, dx=-20, dy=0))
    engine.physical(dict(type='move', x=1919, y=y, dx=20, dy=0))
    now[0] += .2
    engine.tick()
    assert engine.state == 'pending' and engine.backend.captured


def test_local_health_counts_explain_blockers_without_logging_keys_or_pointer_paths(tmp_path):
    engine, now = setup(tmp_path)
    engine.backend.keys.add(225)
    assert engine.health()['blocker'] == 'held-input'
    assert engine.health()['physical_keys'] == 1
    engine.backend.keys.clear()
    engine.release()
    assert engine.health()['blocker'] == 'away-from-connected-edge'
    now[0] += 1
    engine.physical(dict(type='move', x=500, y=500, dx=-20, dy=0))
    engine.physical(dict(type='move', x=1919, y=500, dx=20, dy=0))
    assert engine.health()['blocker'] == 'pending'
    now[0] += .2
    engine.tick()
    assert engine.health()['blocker'] == 'pending' and engine.health()['attempts'] == 1
    now[0] += 2
    engine.tick()
    assert engine.health()['timeouts'] == 1
    assert not {'keys', 'position', 'peer', 'peer_id', 'flow', 'last_position'} & engine.health().keys()


def test_stale_physical_releases_reconcile_only_for_local_owner(tmp_path):
    engine, now = setup(tmp_path)
    calls = []
    engine.backend.keys.add(225)
    engine.backend.reconcile_physical = lambda: calls.append(engine.state)
    engine.tick()
    assert calls == ['local']
    engine.state = 'receiving'
    now[0] += 1
    engine.tick()
    assert calls == ['local']


@pytest.mark.parametrize('side,position,delta', [
    ('left', (0, 500), (-20, 0)), ('right', (1919, 500), (20, 0)),
    ('top', (700, 0), (0, -20)), ('bottom', (700, 1079), (0, 20)),
])
def test_first_outward_edge_move_switches_and_reverses_without_advancing_clock(tmp_path, side, position, delta):
    source, now = setup(tmp_path/'source')
    target, target_now = setup(tmp_path/'target')
    source.settings.set(side=side, dwell_ms=1500)  # Legacy preferences have no effect.
    source.physical(dict(type='move', x=position[0], y=position[1], dx=delta[0], dy=delta[1]))
    assert now[0] == 100 and source.state == 'pending'
    target.receive(source.session.messages[-1])
    source.receive(target.session.messages[-1])
    assert source.state == 'sending' and target.state == 'receiving'
    target.remote_move(-delta[0], -delta[1])
    assert target_now[0] == 100 and target.state == 'local'
    source.receive(target.session.messages[-1])
    assert source.state == 'local' and not source.backend.captured
    source.physical(dict(type='move', x=position[0], y=position[1], dx=delta[0], dy=delta[1]))
    assert now[0] == 100 and source.state == 'pending'


def test_old_captured_motion_is_discarded_after_return_but_new_motion_crosses_immediately(tmp_path):
    engine, now = setup(tmp_path)
    hit_edge(engine, now)
    engine.receive(dict(type='entered'))
    engine.enqueue(dict(type='move', x=0, y=0, dx=20, dy=0))
    old = engine.events.popleft()
    assert old['_captured']
    engine.receive(dict(type='return'))
    messages = len(engine.session.messages)
    engine.physical(old)
    assert engine.state == 'local' and len(engine.session.messages) == messages
    engine.enqueue(dict(type='move', x=1919, y=500, dx=20, dy=0))
    engine.physical(engine.events.popleft())
    assert engine.state == 'pending'
    engine.receive(dict(type='entered'))
    engine.enqueue(dict(type='move', x=0, y=0, dx=-5, dy=0))
    engine.physical(engine.events.popleft())
    assert engine.session.messages[-1] == dict(type='move', dx=-5, dy=0)


def test_inward_or_stationary_edge_motion_does_not_bounce(tmp_path):
    engine, now = setup(tmp_path)
    for dx in (0, -20):
        engine.physical(dict(type='move', x=1919, y=500, dx=dx, dy=0))
        assert engine.state == 'local'


def test_coalesced_reversal_preserves_latest_outward_direction(tmp_path):
    engine, now = setup(tmp_path)
    engine.enqueue(dict(type='move', x=1900, y=500, dx=-20, dy=0))
    engine.enqueue(dict(type='move', x=1919, y=500, dx=20, dy=0))
    event = engine.events.popleft()
    assert event['dx'] == 0
    engine.physical(event)
    assert engine.state == 'pending' and engine.health()['attempts'] == 1


@pytest.mark.parametrize('layout_enabled', [False, True])
@pytest.mark.parametrize('already_released', [False, True])
def test_late_edge_request_cannot_split_a_ctrl_gesture(tmp_path, layout_enabled, already_released):
    from mouseshare.topology import Rect

    source, _ = setup(tmp_path / 'windows')
    target, _ = setup(tmp_path / 'mac')
    a, b = 'a' * 64, 'b' * 64
    for node, own, peer in [(source, a, b), (target, b, a)]:
        node.local_id = own
        node.session.peer_id = peer
        node.session.peer_features = ['multi-v1', 'edge-input-v1']
        node.sessions[peer] = node.session
        node.availability[peer] = True
        node.backend.emit = node.physical
        if layout_enabled:
            node.settings.set(desktop_layout=dict(enabled=True, revision=1, author=a, nodes={
                a: Rect(0, 0, 320, 180).data(), b: Rect(320, 0, 320, 180).data()}))

    source.begin(source.session, 'right', .5)
    target.receive(source.session.messages[-1])
    source.receive(target.session.messages[-1])
    flow = source.flow

    def push_out():
        source.backend.physical(dict(type='move', x=0, y=500, dx=-20, dy=0))
        target.receive(source.session.messages[-1])

    def ctrl(down):
        assert source.backend.physical(dict(type='key', key=224, down=down))
        target.receive(source.session.messages[-1])

    push_out()
    delayed = target.session.messages[-1]
    ctrl(True)
    if already_released:
        ctrl(False)
    source.receive(delayed)
    assert source.health()['ignored_edge_requests'] == 1
    assert source.state == 'sending' and target.state == 'receiving'
    assert source.flow == target.flow == flow and source.backend.captured
    if not already_released:
        assert target.backend.injected_keys == {224}
        before = len(target.session.messages)
        push_out()
        assert len(target.session.messages) == before
        ctrl(False)
    assert not source.backend.keys and not target.backend.injected_keys
    push_out()  # A new outward push at the same pixel may return immediately.
    source.receive(target.session.messages[-1])
    target.receive(source.session.messages[-1])
    assert source.state == target.state == 'local' and not source.backend.captured


def test_stationary_remote_samples_preserve_cursor_and_still_route_at_edge(tmp_path):
    target, _ = setup(tmp_path)
    target.backend.local_keyboard_reclaims = False
    target.receive(dict(type='enter', edge='right', position=.5))
    entry = target.remote_position
    target.backend.keys.add(225)
    target.physical(dict(type='key', key=225, down=True))
    target.remote_move(0, 0, 1)
    assert target.backend.moves == [entry]
    target.remote_move(-20, 0, 1)
    edge = (0, entry[1])
    assert target.backend.moves == [entry, edge]
    target.remote_move(-1, 0, 1)
    target.backend.keys.clear()
    target.physical(dict(type='key', key=225, down=False))
    target.remote_move(-1, 0, 1)
    assert target.backend.moves == [entry, edge]
    assert [m['type'] for m in target.session.messages] == ['entered', 'return']
    assert target.state == 'receiving'
    # Drag targets may rely on continuing drag events at a stationary edge.
    target.backend.injected_buttons.add(1)
    target.remote_move(-1, 0, 1)
    assert target.backend.moves == [entry, edge, edge]
    assert target.health()['stationary_moves_skipped'] == 3
    assert target.health()['receiving_local_keydowns'] == 1


def test_typing_defers_jitter_preserves_fine_motion_and_clicks(tmp_path):
    target, now = setup(tmp_path)
    target.backend.local_keyboard_reclaims = False
    target.receive(dict(type='enter', edge='right', position=.5))
    x, y = target.remote_position
    target.physical(dict(type='key', key=4, down=True))
    target.remote_move(1, 0)
    target.remote_move(-1, 0)
    assert target.backend.moves == [(x, y)]
    target.remote_move(.5, 0)
    target.remote_move(1, 0)
    assert target.backend.moves[-1] == (x+1.5, y)
    target.remote_move(0, 1)
    assert target.backend.moves[-1] == (x+1.5, y)
    now[0] += .16
    target.tick()
    assert target.backend.moves[-1] == (x+1.5, y+1)
    target.physical(dict(type='key', key=4, down=True))
    target.remote_move(-1, 0)
    target.receive(dict(type='button', button=1, down=True))
    assert target.backend.moves[-1] == (x+.5, y+1)
    target.remote_move(1, 0)
    assert target.backend.moves[-1] == (x+1.5, y+1)
    target.receive(dict(type='button', button=1, down=False))
    target.remote_move(.25, 0)
    target.release(False)
    target.receive(dict(type='enter', edge='right', position=.5))
    target.remote_move(1, 0)
    assert target.backend.moves[-1] == (x+1, y)
