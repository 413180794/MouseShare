"""Cross-screen macro protocol and input safety checks with simulated devices."""
from threading import Event

import pytest
from test_engine import FakeBackend, FakeSession

from mouseshare.config import Settings
from mouseshare.network import input_features
from mouseshare.macro_engine import FEATURE, MacroEngine, valid_macro

OFFER = dict(type="macro", op="offer", id="1" * 32, plan="R")


@pytest.mark.parametrize("extra", [
    {"plan": ""}, {"plan": "..."}, {"plan": "L" * 17}, {"plan": "A"},
    {"plan": 1}, {"id": "X" * 32}, {"op": "exec"}, {"path": "cmd"},
])
def test_strict_offer(extra):
    assert valid_macro(OFFER)
    assert not valid_macro({**OFFER, **extra})


def test_features():
    for os_name in ("Windows", "Darwin", "Linux"):
        assert FEATURE in input_features(os_name)
        assert ("text-input-v1" in input_features(os_name)) == (os_name == "Windows")


@pytest.fixture
def pair(tmp_path):
    clock = [100.]
    settings = Settings(tmp_path)
    s = FakeSession()
    s.peer_id = "b" * 64
    s.connected, s.stopped, s.peer_features = True, Event(), [FEATURE]
    settings.set(peers={s.peer_id: {"name": "test"}})
    e = MacroEngine(settings, local_id="a" * 64, clock=lambda: clock[0])
    e.sessions[s.peer_id] = s
    e.availability[s.peer_id] = True
    e.backend = FakeBackend()
    e.backend.focus_token = lambda: (-1, -1)
    e.keys_sent = []
    e.backend.key = lambda k, down: e.keys_sent.append((k, down))
    return e, s, clock


def test_sender(pair):
    e, s, _ = pair
    e.handle_command(dict(action="macro_offer", session=s, plan="L"))
    assert e.current.phase == "sending" and valid_macro(s.messages[-1])


@pytest.mark.parametrize("case", ["unpaired", "disconnected", "replaced", "feature", "paused"])
def test_receiver_gates(pair, case):
    e, s, _ = pair
    if case == "unpaired":
        e.settings.set(peers={})
    elif case == "disconnected":
        s.stopped.set()
    elif case == "replaced":
        e.sessions[s.peer_id] = FakeSession()
    elif case == "feature":
        s.peer_features.clear()
    else:
        e.paused = True
    e.receive(OFFER, s)
    assert e.current is None and not e.keys_sent


def click(e):
    for down in (True, False):
        e.physical(dict(type="button", button=1, down=down))


def test_approval_expires_and_cannot_be_replayed(pair):
    e, s, clock = pair
    e.receive(OFFER, s)
    stale = e.current.local_id
    click(e)
    assert e.current.phase == "review"
    clock[0] += 30
    e.tick()
    assert e.current is None
    e.receive(OFFER, s)
    e.handle_command(dict(action="macro_approve", request=stale))
    assert e.current.phase == "review" and not e.keys_sent


@pytest.mark.parametrize("case", [
    "ok", "esc", "wrong_nonce", "focus", "elevated", "modifier", "timeout", "disconnect", "stop"
])
def test_one_shot_focus_and_step_confirmation(pair, case):
    e, s, clock = pair
    e.receive(OFFER, s)
    e.handle_command(dict(action="macro_approve", request=e.current.local_id))
    assert e.current.phase == "select" and not e.keys_sent
    click(e)
    clock[0] += .41
    e.tick()
    assert e.current.phase == "waiting" and not e.keys_sent
    confirm = dict(s.messages[-1], op="confirm")
    assert valid_macro(confirm)
    if case == "focus":
        e.backend.focus_token = lambda: (-2, -1)
    elif case == "elevated":
        e.backend.foreground_elevated = lambda: (True, "admin")
    elif case == "wrong_nonce":
        confirm["nonce"] = "a" * 32 if confirm["nonce"][0] != "a" else "b" * 32
    elif case == "modifier":
        e.backend.keys.add(224)
    elif case == "timeout":
        clock[0] += .8
    elif case == "disconnect":
        s.connected = False
    elif case == "esc":
        e.physical(dict(type="key", key=41, down=True))
    elif case == "stop":
        e.handle_command(dict(action="macro_stop", request=e.current.local_id))
    e.receive(confirm, s)
    e.receive(confirm, s)
    assert e.current is None
    assert e.keys_sent == ([(79, True), (79, False)] if case == "ok" else [])


def approve(e, s, plan="LR", **kwargs):
    e.receive(dict(OFFER, plan=plan), s)
    e.handle_command(dict(action="macro_approve", request=e.current.local_id, **kwargs))


@pytest.mark.parametrize("case", ["reject", "no_approval", "injected", "synthetic", "right", "release_only",
                                  "own_window", "no_window", "late_click", "late_approval"])
def test_local_consent_and_selection(pair, case):
    e, s, clock = pair
    e.receive(OFFER, s)
    request = e.current.local_id
    if case == "reject":
        e.handle_command(dict(action="macro_stop", request=request))
    elif case != "no_approval":
        if case == "late_approval":
            clock[0] += 30
        e.handle_command(dict(action="macro_approve", request=request, own_windows={99}))
    if case == "late_click":
        clock[0] += 30
    if case in ("own_window", "no_window"):
        e.backend.focus_token = lambda: 99 if case == "own_window" else None
    for down in (True, False):
        if down and case == "release_only":
            continue
        e.physical(dict(type="button", button=2 if case == "right" else 1, down=down,
                        _injected=case == "injected", _synthetic=case == "synthetic"))
    clock[0] += .41
    e.tick()
    assert not e.keys_sent and not any(m.get("op") == "next" for m in s.messages)
    assert not e.current or e.current.phase in ("select", "review")


@pytest.mark.parametrize("case", ["focus", "desktop", "elevated", "physical", "button", "modifier",
                                  "injected_key", "injected_button", "peer", "paused", "replaced",
                                  "revoked", "scroll", "escape", "remote_stop", "input_handoff"])
def test_cancel_between_steps(pair, case):
    e, s, clock = pair
    approve(e, s)
    click(e)
    clock[0] += .41
    e.tick()
    e.receive(dict(s.messages[-1], op="confirm"), s)
    assert e.current.phase == "ready"
    if case == "focus":
        e.backend.focus_token = lambda: None
    elif case == "desktop":
        e.backend.desktop_active = lambda: False
    elif case == "elevated":
        e.backend.foreground_elevated = lambda: (True, "admin")
    elif case == "physical":
        e.backend.keys.add(4)
    elif case == "button":
        e.backend.buttons.add(1)
    elif case == "modifier":
        e.backend.active_modifiers = lambda: [225]
    elif case == "injected_key":
        e.backend.injected_keys.add(79)
    elif case == "injected_button":
        e.backend.injected_buttons.add(1)
    elif case == "peer":
        s.stopped.set()
    elif case == "paused":
        e.paused = True
    elif case == "replaced":
        e.sessions[s.peer_id] = FakeSession()
    elif case == "revoked":
        e.settings.set(peers={})
    elif case == "scroll":
        e.physical(dict(type="scroll", dx=1, dy=0))
    elif case == "escape":
        e.physical(dict(type="key", key=41, down=True))
    elif case == "remote_stop":
        e.receive(dict(type="macro", op="stop", id=OFFER["id"]), s)
    else:
        e.receive(dict(type="enter", edge="right", position=.5), s)
    clock[0] += .1
    e.tick()
    assert e.current is None
    assert e.keys_sent == [(80, True), (80, False)]


def test_full_plan_timing_and_one_nonce_per_step(pair):
    e, s, clock = pair
    plan = "L.R." * 4
    e.backend.focus_token = lambda: 21  # X11
    approve(e, s, plan, own_windows={12})
    click(e)
    nonces = set()
    for i in range(16):
        clock[0] += .39 if i == 0 else .59
        e.tick()
        assert e.current.phase == "ready"
        clock[0] += .02
        e.tick()
        step = s.messages[-1]
        assert valid_macro(step) and step["op"] == "next" and step["nonce"] not in nonces
        nonces.add(step["nonce"])
        e.receive(dict(step, op="confirm"), s)
    assert e.current is None and s.messages[-1]["op"] == "done"
    assert e.keys_sent == [(80, True), (80, False), (79, True), (79, False)] * 4


def test_replayed_step_cannot_advance_plan(pair):
    e, s, clock = pair
    approve(e, s)
    click(e)
    clock[0] += .41
    e.tick()
    confirm = dict(s.messages[-1], op="confirm")
    e.receive(confirm, s)
    clock[0] += .61
    e.tick()
    e.receive(confirm, s)
    assert e.current is None and s.messages[-1]["op"] == "stop"
    assert e.keys_sent == [(80, True), (80, False)]


def test_sender_rejects_duplicate_challenge(pair):
    e, s, _ = pair
    e.handle_command(dict(action="macro_offer", session=s, plan="LR"))
    step = dict(type="macro", op="next", nonce="a" * 32, id=e.current.request)
    e.receive(step, s)
    e.receive(step, s)
    assert [m["op"] for m in s.messages] == ["offer", "confirm", "stop"]
    assert e.current is None


def test_tls_pair_requires_fresh_approval_and_returns_to_sharing(tmp_path, monkeypatch):
    import test_end_to_end as tls
    monkeypatch.setattr(tls, "Engine", MacroEngine)
    source, a = tls.make_node(tmp_path / "source", "source", "right")
    target, b = tls.make_node(tmp_path / "target", "target", "left")
    keys = []
    try:
        target.backend.key = lambda key, down: keys.append((key, down))
        target.backend.focus_token = lambda: (-1, -1)
        a.connect("127.0.0.1", b.port, b.identity.id)
        tls.wait_for(lambda: source.peer_available and target.peer_available)
        for run in range(2):
            source.command("macro_offer", session=source.session, plan="L")
            tls.wait_for(lambda: target.current and target.current.phase == "review")
            assert len(keys) == 2 * run
            request = target.current.local_id
            if run:
                target.command("macro_stop", request=request)
            else:
                target.command("macro_approve", request=request)
                tls.wait_for(lambda: target.current and target.current.phase == "select")
                for down in (True, False):
                    target.backend.physical(dict(type="button", button=1, down=down))
            tls.wait_for(lambda: target.current is source.current is None)
        assert keys == [(80, True), (80, False)]
        source.enqueue(dict(type="move", x=1919, y=500, dx=5, dy=0))
        tls.wait_for(lambda: source.state == "sending" and target.state == "receiving")
        assert not source.error and not target.error
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()


@pytest.mark.parametrize("case", ["expired", "delayed", "disconnected", "local", "busy", "foreign"])
def test_invalid_or_lost_confirmations_never_tap(pair, case):
    e, s, clock = pair
    approve(e, s)
    click(e)
    clock[0] += 1.2 if case == "delayed" else .41
    e.tick()
    if case != "delayed":
        confirm = dict(s.messages[-1], op="confirm")
        if case == "expired":
            clock[0] += .71
        elif case == "disconnected":
            e.handle(dict(type="disconnected", session=s))
        elif case == "local":
            e.release()
        elif case == "busy":
            e.backend.injected_buttons.add(1)
        elif case == "foreign":
            foreign = FakeSession()
            foreign.peer_features = [FEATURE]
            e.receive(confirm, foreign)
            clock[0] += .71
        e.tick()
        e.receive(confirm, s)
    assert e.current is None and not e.keys_sent


def test_legacy_peer_does_not_receive_macro_frames(pair):
    e, s, _ = pair
    s.peer_features = ["sharing-v1", "file-offer-v1", "edge-input-v1"]
    e.handle_command(dict(action="macro_offer", session=s, plan="R"))
    assert not e.current and not s.messages
    assert s.connected and not s.stopped.is_set()


def test_release_even_if_backend_raises(pair):
    e, s, clock = pair
    approve(e, s)
    click(e)
    clock[0] += .41
    e.tick()

    def fail_down(key, down):
        e.keys_sent.append((key, down))
        if down:
            raise OSError

    e.backend.key = fail_down
    confirm = dict(s.messages[-1], op="confirm")
    with pytest.raises(OSError):
        e.receive(confirm, s)
    e.receive(confirm, s)
    assert not e.current and e.keys_sent == [(80, True), (80, False)]
