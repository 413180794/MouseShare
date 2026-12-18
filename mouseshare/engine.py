"""Input ownership: one physical source, many authenticated peers, explicit flow tokens."""
import collections
import threading
import time
import uuid

from .diagnostics import MODIFIER_IDS, app_version, candidate, diagnostics, trigger_fields
from .pointer_trace import trace
from .i18n import tr
from .displays import crossing, native, normalized, project
from .input.keymap import classify_text_unit
from .protocol import OPPOSITE
from .remote_actions import RemoteActions
from .topology import layout_key, neighbor, validate_layout

_OS_LABEL = {'Darwin': 'macOS', 'Windows': 'Windows', 'Linux': 'Linux'}

# Fixed bound from the cancel, on the monotonic clock. Later swallowed units,
# a resumed share, and another overflow in the same input epoch must not move
# it. The notice is not the block: it names the reason and this one-second
# limit, stores no code units, and showing or clearing it does not change
# _text_guard_until.
#
# Windows reports macro text, touch keyboards and dictation with the same
# injected VK_PACKET flags, so they cannot be told apart. Dictation can be
# dropped for at most 1.000s after the cancel. Entering a share again at
# +0.300s leaves 0.700s, and does not start another second. A new physical
# key-down or mouse-button-down ends the block immediately; auto-repeat of a
# key already held does not. At the deadline, injected text is delivered at
# once. Ordinary VK injection is never swallowed. If one key-up is lost, only
# the next down of that same key fails to end the block, and only until the
# original deadline.
TEXT_CANCEL_GUARD_S = 1.0

_TEXT_CANCEL_VOICE = '这 1 秒内的语音听写也无法区分，会被一并丢掉；重新共享不另计时。'

_TEXT_CANCEL_NOTICE = {
    'queue': '输入队列已满，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'pending': '等待进入对端时输入过多，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'timeout': '进入对端超时，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'send': '发送失败，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'disconnect': '连接已断开，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'focus': '前台或屏幕已切换，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'system': '系统暂停了共享，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
    'panic': '共享已停止，本次文本转发已取消。仍在输入的宏文本不会进入本机，也没有发到对端。' + _TEXT_CANCEL_VOICE,
}


def at_edge(side, x, y, bounds, margin=2):
    left, top, width, height = bounds
    return {'left': x <= left+margin, 'right': x >= left+width-1-margin,
            'top': y <= top+margin, 'bottom': y >= top+height-1-margin}[side]


def entry_point(edge, ratio, bounds, inset=8):
    x, y, width, height = bounds
    if edge in {'left', 'right'}:
        return (x+inset if edge == 'left' else x+width-1-inset, y+ratio*(height-1))
    return x+ratio*(width-1), y+inset if edge == 'top' else y+height-1-inset


def peer_id(session):
    return getattr(session, 'peer_id', '') if session else ''


def supports(session, feature):
    return feature in getattr(session, 'peer_features', []) if session else False


class Engine:
    def __init__(self, settings, notify=lambda state: None, clock=time.monotonic, *, local_id='', auxiliary=lambda e: None):
        self.settings, self.notify, self.clock = settings, notify, clock
        self.local_id, self.auxiliary = local_id, auxiliary
        self.backend = self.session = None
        self.sessions, self.availability, self.paste_ready = {}, {}, {}
        self.participants = {}
        self.flow = None
        self.controller = False
        self.state = 'local'
        self.remote_actions = RemoteActions(clock)
        self._sent_modifiers = set()
        self.settings.actions_editable = lambda: self.state == 'local'
        self.peer_available = self.paused = self.system_blocked = False
        self.manual_game = settings.get('game_mode')
        self.auto_reason = self.error = ''
        self.elevated_foreground = ''
        self.route_edge = None
        self.input_epoch = 0
        self.input_revision = 0
        self.last_position = self.remote_position = (0, 0)
        self.posted_position = self.remote_position
        self.typing_until = 0
        self.incoming_edge = 'left'
        self.handoff_side, self.handoff_ratio = settings.get('side'), 0.5
        self.pending_since = self.last_auto = 0
        self.pending_events = []
        self.last_status = None
        self.activity_counter = 0
        self.edge_target = None
        self.handoff_point = None
        self.last_screen = None
        self.last_tick = self.clock()
        self.handoff_attempts = self.handoff_timeouts = 0
        self.receiving_local_keydowns = self.stationary_moves_skipped = 0
        self.ignored_edge_requests = 0
        self.handoff_durations = collections.deque(maxlen=64)
        self.pending_moves_discarded = 0
        self.text_notice = ''
        self.text_unsupported_dropped = 0
        self.text_rejected = 0
        self.text_overflow_dropped = 0
        self.text_overflow_hold = False
        self._text_notice_key = None
        self._text_notice_kind = None
        self._text_guard_until = 0.0
        self._text_guard_reason = ''
        self._text_guard_epoch = None
        self._text_lock = threading.Lock()
        self._text_high = None
        self._text_high_key = None
        self._text_cancel_low = False
        self._text_swallow_up = False
        self._remote_high = None
        self._remote_key = None
        self.health_transitions = collections.deque(maxlen=32)
        self.events = collections.deque()
        self.condition = threading.Condition()
        self.stopped = False
        self.thread = None

    @property
    def game(self):
        return bool(self.manual_game or self.auto_reason)

    @property
    def available(self):
        return bool(self.backend and self.backend.ready() and not self.game and not self.paused and not self.system_blocked)

    def layout(self):
        value = self.settings.get('desktop_layout', {})
        return value if self.local_id and value.get('enabled') and self.local_id in value.get('nodes', {}) else None

    def enqueue(self, event):
        with self.condition:
            if self.stopped:
                return False
            if len(self.events) > 2048:
                self.events.clear()
                # Any overflow while a macro is being shared can leave a text tail.
                # The guard is armed here, on the hook thread, before the panic runs.
                if self._sharing_injected_macro():
                    self.arm_text_cancel_guard('queue')
                self.events.append({'type': 'command', 'action': 'panic'})
                self.condition.notify()
                return False
            if event.get('type') == 'move':
                event = dict(event, _epoch=self.input_epoch,
                             _captured=bool(self.backend and self.backend.captured),
                             _last_dx=event['dx'], _last_dy=event['dy'])
            if (event.get('type') == 'move' and self.events and self.events[-1].get('type') == 'move'
                    and self.events[-1].get('_epoch') == event.get('_epoch')
                    and self.events[-1].get('_captured') == event.get('_captured')):
                previous = self.events[-1]
                event = {**event, 'dx': previous['dx']+event['dx'], 'dy': previous['dy']+event['dy']}
                self.events[-1] = event
            else:
                self.events.append(event)
            self.condition.notify()
        return True

    def command(self, action, **extra):
        self.enqueue(dict(type='command', action=action, **extra))

    def sync_backend_settings(self):
        if self.backend:
            forward = bool(self.settings.get('forward_injected', False))
            triggers = self.settings.get('passthrough_triggers', [])
            diag = bool(self.settings.get('macro_diagnostics', False))
            self.backend.configure(
                forward_injected=forward,
                passthrough_triggers=triggers,
                macro_diagnostics=diag,
            )
            from .macro_log import macro_log
            macro_log.configure(
                diag,
                self.settings.directory,
                forward_injected=forward,
                passthrough_triggers=triggers,
            )

    def start(self):
        self.sync_backend_settings()
        self.thread = threading.Thread(target=self.run, daemon=True, name='input-owner')
        self.thread.start()

    def run(self):
        while not self.stopped:
            try:
                with self.condition:
                    if not self.events:
                        self.condition.wait(0.012)
                    batch = [self.events.popleft() for _ in range(min(128, len(self.events)))]
                self.tick()
                for event in batch:
                    self.handle(event)
                self.tick()
            except Exception as exc:
                self.error = tr('共享已安全停止（{p0}），请重新检查权限', p0=type(exc).__name__)
                self.paused = True
                self.release(True, text_cancel='panic')
                self.status()

    def send(self, message):
        if message['type'] == 'move':
            trace.record('send_move', dx=message['dx'], dy=message['dy'], state=self.state)
        if self.flow and message['type'] not in {'available', 'blocked'}:
            message = {**message, 'flow': self.flow}
        queued = bool(self.session and self.session.send(message))
        kind = message['type']
        if kind == 'enter':
            self._sent_modifiers = set(message.get('modifiers', ())) & MODIFIER_IDS
            diagnostics.record('enter_sent', peer_id=peer_id(self.session), queued=queued,
                               modifiers=sorted(self._sent_modifiers))
        elif kind in ('key', 'button') and candidate(kind, message[kind]):
            code = message[kind]
            if queued and kind == 'key' and code in MODIFIER_IDS:
                if message['down']:
                    self._sent_modifiers.add(code)
                else:
                    self._sent_modifiers.discard(code)
            diagnostics.record('send', peer_id=peer_id(self.session), queued=queued,
                               down=message['down'], modifiers=sorted(self._sent_modifiers),
                               **trigger_fields(kind, code))
        if queued:
            return True
        if self.state != 'local':
            self.release(True, text_cancel='send' if self.state in {'sending', 'pending'} else None)
        return False

    def announce(self):
        message = {'type': 'available' if self.available else 'blocked'}
        targets = list(self.sessions.values()) or ([self.session] if self.session else [])
        for session in targets:
            session.send(message)

    def broadcast(self, message, feature, exclude=None):
        for session in list(self.sessions.values()):
            if session is not exclude and supports(session, feature):
                session.send(message)

    def text_forward_supported(self):
        """Whether the current share can accept a text unit. None when text is not being forwarded."""
        if self.state not in {'sending', 'pending'} or self.session is None:
            return None
        return supports(self.session, 'text-input-v1')

    def _injected_forwarding_enabled(self):
        backend = self.backend
        if backend is not None and backend.forward_injected:
            return True
        return bool(self.settings.get('forward_injected', False))

    def _sharing_injected_macro(self):
        return self.state in {'sending', 'pending'} and self._injected_forwarding_enabled()

    def arm_text_cancel_guard(self, reason):
        """Hold the in-flight macro's injected text until a fixed monotonic deadline.

        A later unit does not move the deadline. A second cancel while the guard
        is already live does not extend it. Returns 'new', 'kept', or 'skip'.
        The notice and the diagnostic name the reason only. They do not store text.
        """
        if reason not in _TEXT_CANCEL_NOTICE:
            reason = 'panic'
        if not self._injected_forwarding_enabled():
            return 'skip'
        if not self._sharing_injected_macro() and not self.text_overflow_hold:
            return 'skip'
        with self._text_lock:
            now = self.clock()
            if self.text_overflow_hold and now < self._text_guard_until:
                return 'kept'
            # release() bumps input_epoch after arming, so the next share can
            # open its own window. A stall that never reaches release keeps
            # this epoch, and a later overflow must not add another second.
            if self._text_guard_epoch == self.input_epoch:
                if self.text_overflow_hold and now >= self._text_guard_until:
                    self.text_overflow_hold = False
                    self._clear_cancel_notice_locked()
                return 'kept'
            self.text_overflow_hold = True
            self._text_guard_until = now + TEXT_CANCEL_GUARD_S
            self._text_guard_reason = reason
            self._text_guard_epoch = self.input_epoch
            self._text_high = None
            self._text_high_key = None
            self._text_cancel_low = False
            self._text_swallow_up = False
            self._text_notice_kind = 'cancel'
            self.text_notice = tr(_TEXT_CANCEL_NOTICE[reason])
        self._record_text_cancel(reason)
        self.auxiliary(dict(type='text_cancelled', reason=reason))
        return 'new'

    def _record_text_cancel(self, reason):
        from .macro_log import macro_log
        # One line per cancel. The hook must not log each swallowed unit.
        macro_log.record('key', action='dropped_text_cancelled', reason=reason)

    def _clear_cancel_notice_locked(self):
        if self._text_notice_kind == 'cancel':
            self.text_notice = ''
            self._text_notice_kind = None
            self._text_guard_reason = ''

    def _guard_live_locked(self):
        if not self.text_overflow_hold:
            return False
        if not self._injected_forwarding_enabled():
            self.text_overflow_hold = False
            self._text_guard_until = 0.0
            self._clear_cancel_notice_locked()
            return False
        if self.clock() >= self._text_guard_until:
            self.text_overflow_hold = False
            self._text_guard_until = 0.0
            self._clear_cancel_notice_locked()
            return False
        return True

    def swallow_cancelled_text(self, action, unit=None):
        """Drop one injected text event from the cancelled macro. Do not extend the deadline."""
        with self._text_lock:
            if not self._guard_live_locked():
                return False
            if action == 'text':
                self.text_overflow_dropped += 1
                # A high half swallowed now must take its low half with it, even
                # when the deadline falls between the two hook events. The unit
                # itself is not stored. A following scalar or low consumes it.
                kind = classify_text_unit(unit)
                if kind == 'high':
                    self._text_cancel_low = True
                elif kind in {'low', 'scalar', 'illegal'}:
                    self._text_cancel_low = False
            return True

    def end_local_text_hold(self):
        """A physical press arrived, so stop cancelling injected text.

        Key and button releases do not call this. The trigger key coming up
        must not let the rest of the macro through.
        """
        with self._text_lock:
            self.text_overflow_hold = False
            self._text_guard_until = 0.0
            self._text_cancel_low = False
            self._text_swallow_up = False
            self._clear_cancel_notice_locked()

    def expire_text_cancel_guard(self):
        with self._text_lock:
            if self.text_overflow_hold:
                self._guard_live_locked()

    def note_text_overflow_unit(self):
        """Count one cancelled code unit. The unit itself is not stored."""
        self.swallow_cancelled_text('text')

    def take_cancelled_low(self, unit):
        """Swallow the low surrogate of a character this session already cancelled.

        A different text unit ends the hold. Local typing is not left blocked.
        """
        with self._text_lock:
            if not self._text_cancel_low:
                return None
            if classify_text_unit(unit) == 'low':
                self._text_cancel_low = False
                self._text_swallow_up = True
                self.text_rejected += 1
                return 'drop'
            self._text_cancel_low = False
            return None

    def take_cancelled_up(self):
        with self._text_lock:
            if not self._text_swallow_up:
                return None
            self._text_swallow_up = False
            return 'drop'

    def _abandon_outgoing_text(self, arm_low):
        high = self._text_high
        self._text_high = None
        self._text_high_key = None
        if arm_low and high is not None:
            self._text_cancel_low = True
            self._text_swallow_up = False
            self.text_rejected += 1

    def _clear_incoming_text(self):
        self._remote_high = None
        self._remote_key = None

    def _unsupported_text_message(self):
        count = self.text_unsupported_dropped
        peer_os = getattr(self.session, 'peer_os', '') if self.session else ''
        label = _OS_LABEL.get(peer_os, '')
        if label and label != 'Windows':
            return tr(
                '对端是 {p0}，该平台不接收 Unicode 文本。本次共享已丢弃 {p1} 个码元，这些字符没有发到对端。',
                p0=label, p1=count)
        if label == 'Windows':
            return tr(
                '对端是 Windows，但这一版本没有 Unicode 文本转发。本次共享已丢弃 {p0} 个码元，这些字符没有发到对端。',
                p0=count)
        return tr(
            '对端没有声明平台，也没有 Unicode 文本转发。本次共享已丢弃 {p0} 个码元，这些字符没有发到对端。',
            p0=count)

    def _note_unsupported_text(self):
        self.text_unsupported_dropped += 1
        key = (self.flow, peer_id(self.session))
        first = key != self._text_notice_key
        self._text_notice_key = key
        self._text_notice_kind = 'unsupported'
        self.text_notice = self._unsupported_text_message()
        if first:
            peer_os = getattr(self.session, 'peer_os', '') if self.session else ''
            if peer_os not in _OS_LABEL:
                peer_os = ''
            self.auxiliary(dict(type='text_unsupported', count=self.text_unsupported_dropped, peer_os=peer_os))

    def _cancel_text_overflow(self, units):
        self.text_overflow_dropped += units
        self.arm_text_cancel_guard('pending')
        self.release(True)

    def _emit_text_units(self, units):
        if self.state == 'pending':
            if len(self.pending_events) + len(units) > 256:
                self._cancel_text_overflow(len(units))
                return
            for unit in units:
                self.input_revision += 1
                self.pending_events.append({'type': 'text', 'unit': unit})
            return
        for unit in units:
            self.input_revision += 1
            if not self.send({'type': 'text', 'unit': unit}):
                return

    def _forward_text(self, event):
        unit = event.get('unit')
        kind = classify_text_unit(unit)
        if kind == 'invalid':
            return
        if not supports(self.session, 'text-input-v1'):
            self._note_unsupported_text()
            return
        session_key = (self.flow, peer_id(self.session))
        if kind == 'high':
            if self._text_high is not None:
                self.text_rejected += 1
            self._text_high = unit
            self._text_high_key = session_key
            return
        if kind == 'low':
            high, held = self._text_high, self._text_high_key
            self._text_high = None
            self._text_high_key = None
            if high is None or held != session_key:
                self.text_rejected += 1
                return
            self._emit_text_units((high, unit))
            return
        if self._text_high is not None:
            self._text_high = None
            self._text_high_key = None
            self.text_rejected += 1
        if kind == 'illegal':
            self.text_rejected += 1
            return
        self._emit_text_units((unit,))

    def _incoming_text_units(self, unit, session):
        kind = classify_text_unit(unit)
        key = (self.flow, peer_id(session))
        if kind == 'high':
            if self._remote_high is not None:
                self.text_rejected += 1
            self._remote_high = unit
            self._remote_key = key
            return ()
        if kind == 'low':
            high, held = self._remote_high, self._remote_key
            self._remote_high = None
            self._remote_key = None
            if high is None or held != key or session is not self.session:
                self.text_rejected += 1
                return ()
            return (high, unit)
        if self._remote_high is not None:
            self._remote_high = None
            self._remote_key = None
            self.text_rejected += 1
        if kind != 'scalar':
            if kind == 'illegal':
                self.text_rejected += 1
            return ()
        return (unit,)

    def release(self, tell_peer=True, *, return_edge=None, return_ratio=None, return_point=None, text_cancel=None):
        prior, flow = self.state, self.flow
        if prior != 'local':
            diagnostics.record('release', peer_id=peer_id(self.session), prior=prior)
        self._sent_modifiers.clear()
        self.remote_actions.reset()
        armed = 'skip'
        if text_cancel and prior in {'sending', 'pending'}:
            armed = self.arm_text_cancel_guard(text_cancel)
        if armed == 'skip' and self._text_notice_kind == 'unsupported':
            # The share is over. Do not leave its drop notice on screen.
            self.text_notice = ''
            self._text_notice_kind = None
            self._text_notice_key = None
        with self._text_lock:
            self._abandon_outgoing_text(True)
            self._clear_incoming_text()
        targets = list(self.participants.values()) if self.controller else []
        if self.session and self.session not in targets:
            targets.append(self.session)
        trace.record('release', prior=prior, tell_peer=tell_peer)
        self.state = 'local'
        self.input_epoch += 1
        self.route_edge = None
        self.edge_target = None
        self.pending_events.clear()
        self.backend.capture(False)
        self.backend.cursor_hidden(False)
        try:
            self.backend.release_all()
        except OSError:
            self.error = tr('系统阻止了按键释放，请检查目标程序权限')
        if prior in {'sending', 'pending'}:
            edge = return_edge or self.handoff_side
            ratio = self.handoff_ratio if return_ratio is None else return_ratio
            point = return_point or (self.handoff_point if return_ratio is None else None)
            screen = self.backend.screen_info()
            position = (native(point, screen) if point else
                        project(entry_point(edge, ratio, self.backend.bounds()), screen))
            self.backend.move(*position)
            self.last_position = position
        if tell_peer:
            for session in targets:
                message = {'type': 'release'}
                if flow and supports(session, 'multi-v1'):
                    message['flow'] = flow
                session.send(message)
        self.participants.clear()
        self.controller = False
        self.flow = None

    def apply_layout(self, value, session=None):
        value = validate_layout(value)
        if self.local_id not in value['nodes']:
            if session:
                return
            raise ValueError(tr('布局必须包含本机'))
        if session and (peer_id(session) not in value['nodes'] or layout_key(value) <= layout_key(
                self.settings.get('desktop_layout', {}))):
            return
        sharing = self.state in {'sending', 'pending'}
        self.release(True, text_cancel='focus' if sharing else None)
        self.settings.set(desktop_layout=value)
        self.broadcast(dict(type='layout', layout=value), 'layout-v1', exclude=session)
        self.auxiliary(dict(type='layout_applied', layout=value))

    def handle(self, event):
        kind = event['type']
        if kind == 'command':
            self.handle_command(event)
        elif kind == 'connected':
            session = event['session']
            diagnostics.record('connected', peer_id=peer_id(session),
                               version=app_version(getattr(session, 'peer_version', None)))
            self.sessions[peer_id(session)] = session
            self.availability[peer_id(session)] = False
            if self.session is None:
                self.session = session
                self.peer_available = False
            self.announce()
            layout = self.layout()
            if layout and supports(session, 'layout-v1'):
                session.send(dict(type='layout', layout=layout))
            self.auxiliary(dict(type='peer_connected', session=session))
        elif kind == 'disconnected':
            session = event['session']
            key = peer_id(session)
            diagnostics.record('disconnected', peer_id=key)
            if self.session is session or self.participants.get(key) is session:
                self.release(True, text_cancel='disconnect' if self.state in {'sending', 'pending'} else None)
            if self.sessions.get(key) is session:
                self.sessions.pop(key, None)
                self.availability.pop(key, None)
                self.paste_ready.pop(key, None)
            if self.session is session:
                self.session = next(iter(self.sessions.values()), None)
                self.peer_available = self.availability.get(peer_id(self.session), False)
        elif kind == 'network':
            session = event['session']
            if session in self.sessions.values() or session is self.session:
                self.receive(event['message'], session)
        else:
            self.physical(event)
        self.status()

    def handle_command(self, event):
        action = event['action']
        if action == 'game':
            self.manual_game = not self.manual_game
            self.settings.set(game_mode=self.manual_game)
            self.release(True)
            self.announce()
        elif action == 'pause':
            self.paused = not self.paused
            self.release(True)
            self.announce()
        elif action == 'panic':
            self.release(True)
        elif action == 'changed':
            self.sync_backend_settings()
            self.release(True)
            self.announce()
        elif action == 'select_peer':
            if self.state == 'local' and event.get('peer') in self.sessions:
                self.session = self.sessions[event['peer']]
                self.peer_available = self.availability.get(event['peer'], False)
        elif action == 'switch_peer':
            if self.state != 'local':
                self.release(True)
            elif self.available:
                target = self.sessions.get(event.get('peer')) if event.get('peer') else self.session
                if target and self.availability.get(peer_id(target), self.peer_available):
                    for key in list(self.backend.keys):
                        self.backend.key(key, False)
                    self.backend.keys.clear()
                    self.handoff_side = self.settings.get('side')
                    self.handoff_ratio = 0.5
                    self.handoff_point = None
                    self.begin(target, self.handoff_side, 0.5)
        elif action == 'layout':
            self.apply_layout(event['layout'])
        elif action in {'share_copy', 'share_paste'} and self.available:
            operation = 'copy' if action == 'share_copy' else 'paste'
            if self.state == 'sending' and supports(self.session, 'file-offer-v1'):
                self.send(dict(type='clipboard_action', action=operation))
            elif self.state in {'local', 'receiving'}:
                self.auxiliary(dict(type='clipboard_action', action=operation, session=None))
        elif action == 'permissions':
            self.backend.start()
            self.error = self.backend.error
            self.announce()
        elif action == 'stop':
            self.release(True)
            self.stopped = True

    def activity(self, event):
        kind = event['type']
        if ((kind in {'move', 'scroll'} and (event.get('dx') or event.get('dy')))
                or kind == 'button' and event.get('down')
                or kind == 'key' and event.get('down') and event.get('key', 0) < 224
                or kind == 'text'):
            self.activity_counter += 1

    def edge_candidates(self, position, bounds):
        return [side for side in ('left', 'right', 'top', 'bottom') if at_edge(side, *position, bounds)]

    def edge_ratio(self, side, position, bounds):
        x, y = position
        left, top, width, height = bounds
        return max(0, min(1, (y-top)/max(1, height-1) if side in {'left', 'right'} else (x-left)/max(1, width-1)))

    def target_at(self, side, ratio):
        layout = self.layout()
        if not layout:
            return (peer_id(self.session), ratio) if side == self.settings.get('side') and self.session else None
        return neighbor(layout['nodes'], self.local_id, side, ratio)

    def screens(self):
        screens = {key: getattr(session, 'peer_screen', {}) or dict(w=1920, h=1080)
                   for key, session in self.sessions.items()}
        screens[self.local_id] = self.backend.screen_info()
        return screens

    def crossing(self, source, side, point):
        layout = self.layout()
        return crossing(layout['nodes'], self.screens(), source, side, point) if layout else None

    def physical(self, event):
        if event.get('_injected') and self.state not in {'sending', 'pending'}:
            return
        if event['type'] == 'move' and (event.get('_epoch', self.input_epoch) != self.input_epoch
                or self.state == 'local' and event.get('_captured', False)):
            return
        self.activity(event)
        kind = event['type']
        if kind == 'key' and self.state in {'receiving', 'standby'}:
            trace.record('local_key', down=event['down'], state=self.state)
        if self.state in {'receiving', 'standby'}:
            if kind == 'text':
                return
            if kind == 'key' and self.state == 'receiving' and not self.backend.local_keyboard_reclaims:
                if event['down']:
                    self.receiving_local_keydowns += 1
                    if event['key'] < 224:
                        self.typing_until = self.clock() + 0.15
                return
            if kind in {'key', 'button'}:
                reclaim = event['down']
            else:
                reclaim = not event.get('_momentum') and (
                    event['dx'] or event['dy'] or event.get('_last_dx') or event.get('_last_dy'))
            if reclaim:
                self.release(True)
            # A move that reclaimed the pointer belongs to the previous flow.
            # A fresh local move can cross immediately, even at the same edge.
            return
        if self.state in {'sending', 'pending'}:
            if kind == 'text':
                unit = event.get('unit')
                if self.swallow_cancelled_text('text', unit) or self.take_cancelled_low(unit) == 'drop':
                    return
                self._forward_text(event)
                return
            message = {k: v for k, v in event.items() if k not in {'x', 'y'} and not k.startswith('_')}
            if kind in {'key', 'button'}:
                self.input_revision += 1
            elif kind == 'move' and supports(self.session, 'edge-input-v1'):
                message['input_revision'] = self.input_revision
            if kind in {'move', 'scroll'}:
                limit = 8192 if kind == 'move' else 100
                for axis in ('dx', 'dy'):
                    message[axis] = max(-limit, min(limit, message[axis]))
            if self.state == 'pending':
                if kind == 'move':
                    self.pending_moves_discarded += 1
                    return
                if len(self.pending_events) >= 256:
                    self.release(True, text_cancel='pending')
                else:
                    self.pending_events.append(message)
            else:
                self.send(message)
            return
        if kind == 'move':
            self.last_position = event['x'], event['y']
            bounds = self.backend.monitor_at(self.last_position) if self.layout() else self.backend.bounds()
            screen = self.backend.screen_info()
            candidates = []
            dx, dy = event.get('_last_dx', event['dx']), event.get('_last_dy', event['dy'])
            for side in self.edge_candidates(self.last_position, bounds):
                outward = {'left': dx < 0, 'right': dx > 0, 'top': dy < 0, 'bottom': dy > 0}[side]
                if not outward:
                    continue
                ratio = self.edge_ratio(side, self.last_position, self.backend.bounds())
                point = normalized(self.last_position, screen)
                mapped = self.crossing(self.local_id, side, point)
                target = mapped[:2] if mapped else (self.target_at(side, ratio) if not self.layout() else None)
                if target:
                    key, target_ratio = target
                    available = self.availability.get(key, self.peer_available if key == peer_id(self.session) else False)
                    if available:
                        candidates.append((key, side, ratio, target_ratio, mapped[2] if mapped else None, point))
            target = candidates[0] if len(candidates) == 1 else None
            self.edge_target = target
            if target and self.available and not self.backend.keys and not self.backend.buttons:
                key, side, source_ratio, target_ratio, target_point, source_point = target
                session = self.sessions.get(key) or (self.session if key == peer_id(self.session) else None)
                if session:
                    self.handoff_side, self.handoff_ratio = side, source_ratio
                    monitor = self.backend.monitor_at(self.last_position)
                    self.handoff_point = (normalized(entry_point(side, self.edge_ratio(side, self.last_position, monitor),
                                                                monitor), screen) if len(screen['monitors']) > 1 else None)
                    self.begin(session, side, target_ratio, point=target_point)
        elif kind in {'key', 'button'}:
            self.edge_target = None

    def begin(self, session, side, ratio, *, keep_capture=False, point=None):
        with self._text_lock:
            held = self._text_high is not None
            # Injected text has no session id, so a resumed share cannot tell the
            # old tail from dictation. Keep only the time still left. Do not start
            # another second, and do not clear a low half that is still missing.
            guard_live = (self.text_overflow_hold and self.clock() < self._text_guard_until
                          and self._injected_forwarding_enabled())
            self._abandon_outgoing_text(True)
            if not held and not guard_live:
                self._text_cancel_low = False
                self._text_swallow_up = False
            if not guard_live:
                self.text_overflow_hold = False
                self._text_guard_until = 0.0
                self._text_guard_reason = ''
                self._text_notice_kind = None
                self.text_notice = ''
        self.text_unsupported_dropped = 0
        self._text_notice_key = None
        self.handoff_attempts += 1
        self.input_revision += 1
        if not keep_capture:
            self.input_epoch += 1
            self.flow = uuid.uuid4().hex if supports(session, 'multi-v1') else None
            self.controller = True
            self.participants = {peer_id(session): session}
            self.backend.capture(True)
        self.session = session
        self.peer_available = self.availability.get(peer_id(session), self.peer_available)
        self.state, self.pending_since = 'pending', self.clock()
        self.pending_events.clear()
        self.edge_target = None
        layout = self.layout()
        if layout and supports(session, 'layout-v1'):
            session.send(dict(type='layout', layout=layout))
        message = dict(type='enter', edge=side, position=ratio)
        if point and supports(session, 'monitors-v1'):
            message['point'] = point
        locks = self.backend.lock_states()
        if locks:
            message['locks'] = locks
        modifiers = self.backend.active_modifiers()
        if modifiers:
            message['modifiers'] = modifiers
        self.send(message)

    def tick(self):
        now = self.clock()
        self.last_tick = now
        self.expire_text_cancel_guard()
        if self.state == 'receiving' and self.remote_position != self.posted_position and now >= self.typing_until:
            self.post_remote_position()
        if now-self.last_auto > 0.5:
            self.last_auto = now
            if self.state == 'local' and (self.backend.keys or self.backend.buttons):
                self.backend.reconcile_physical()
            screen = self.backend.screen_info()
            if screen != self.last_screen:
                if self.last_screen is not None:
                    self.release(True, text_cancel='focus')
                self.last_screen = screen
                self.broadcast(dict(type='screen', screen=screen), 'monitors-v1')
                self.auxiliary(dict(type='screens_changed'))
            blocked = not self.backend.desktop_active()
            if blocked != self.system_blocked:
                self.system_blocked = blocked
                self.release(True, text_cancel='system')
                self.announce()
            elevated, elevated_exe = self.backend.foreground_elevated()
            self.elevated_foreground = (elevated_exe or tr('管理员窗口')) if elevated else ''
            process, fullscreen = self.backend.foreground()
            games = {name.casefold() for name in self.settings.get('game_processes')}
            reason = tr('游戏进程：{p0}', p0=process) if process.casefold() in games else (
                tr('前台全屏窗口') if fullscreen and self.settings.get('auto_fullscreen') else '')
            if reason != self.auto_reason:
                before = self.game
                self.auto_reason = reason
                if before != self.game:
                    self.release(True, text_cancel='focus')
                    self.announce()
        if self.state == 'pending' and now-self.pending_since > 1.5:
            self.handoff_timeouts += 1
            self.release(True, text_cancel='timeout')
        self.status()

    def health(self):
        """Local operational state, without key values, pointer paths or device IDs."""
        now = self.clock()
        if self.state != 'local':
            blocker = self.state
        elif not self.available:
            blocker = 'local-blocked'
        elif not self.session:
            blocker = 'disconnected'
        elif self.backend.keys or self.backend.buttons:
            blocker = 'held-input'
        elif not self.peer_available and not any(self.availability.values()):
            blocker = 'peer-blocked'
        else:
            blocker = 'away-from-connected-edge'
        return dict(blocker=blocker, engine_age_ms=round(max(0, now-self.last_tick)*1000),
                    connected_peers=len(self.sessions), peer_available=self.peer_available,
                    receiving_local_keydowns=self.receiving_local_keydowns,
                    stationary_moves_skipped=self.stationary_moves_skipped,
                    physical_keys=len(self.backend.keys), physical_buttons=len(self.backend.buttons),
                    injected_keys=len(self.backend.injected_keys), injected_buttons=len(self.backend.injected_buttons),
                    attempts=self.handoff_attempts, timeouts=self.handoff_timeouts,
                    ignored_edge_requests=self.ignored_edge_requests,
                    handoff_ms=list(self.handoff_durations), pending_moves_discarded=self.pending_moves_discarded,
                    edge_pressure_moves=getattr(self.backend, 'edge_pressure_moves', 0),
                    stationary_hook_moves=getattr(self.backend, 'stationary_hook_moves', 0),
                    recovered_releases=self.backend.recovered_releases,
                    tap_interruptions=getattr(self.backend, 'tap_interruptions', 0),
                    text_unsupported_dropped=self.text_unsupported_dropped,
                    text_rejected=self.text_rejected,
                    text_overflow_dropped=self.text_overflow_dropped)

    def flow_matches(self, message, session):
        return not supports(session, 'multi-v1') or bool(self.flow and message.get('flow') == self.flow)

    def _intercept_action(self, session, kind, code, down):
        key, epoch, flow = peer_id(session), self.input_epoch, self.flow
        rules = self.remote_actions.rules

        def current():
            return (not self.stopped and self.state == 'receiving' and self.available
                    and session is self.session and self.sessions.get(key) is session
                    and getattr(session, 'connected', False) and getattr(session, 'accepted', False)
                    and getattr(session, 'lane', None) == 'input' and not session.stopped.is_set()
                    and key in self.settings.get('peers')
                    and self.input_epoch == epoch and self.flow == flow and self.remote_actions.rules is rules)

        consumed = self.remote_actions.intercept(kind, code, down, key, current,
                                                 self.backend.release_action_modifiers)
        if not consumed and down:
            self._restore_action_modifiers()
        return consumed

    def _restore_action_modifiers(self):
        # Preserve a still-held chord when the next ordinary input arrives.
        released = self.remote_actions.released_modifiers
        for mod in sorted(released):
            self.backend.key(mod, True)
        released.clear()

    def receive(self, message, session=None):
        session = session or self.session
        kind, key = message['type'], peer_id(session)
        if kind in {'enter', 'entered', 'release', 'return', 'route', 'standby', 'blocked', 'available'}:
            trace.record('receive_control', kind=kind, state=self.state)
            diagnostics.record('receive_control', kind=kind, state=self.state, peer_id=key)
        if kind == 'screen' and supports(session, 'monitors-v1'):
            from .displays import validate_screen
            screen = validate_screen(message.get('screen'))
            if screen and screen != getattr(session, 'peer_screen', {}):
                if self.state != 'local':
                    sharing = self.state in {'sending', 'pending'}
                    self.release(True, text_cancel='focus' if sharing else None)
                session.peer_screen = screen
                self.auxiliary(dict(type='screens_changed'))
            return
        if kind in {'available', 'blocked'}:
            self.route_edge = None
            self.availability[key] = kind == 'available'
            if session is self.session:
                self.peer_available = kind == 'available'
            if kind == 'blocked' and (session is self.session or self.participants.get(key) is session):
                self.release(True, text_cancel='disconnect' if self.state in {'sending', 'pending'} else None)
            return
        if kind == 'paste_ready':
            self.paste_ready[key] = message['ready']
            return
        if kind == 'layout':
            self.apply_layout(message['layout'], session)
            return
        if kind in {'file_offer', 'file_clear', 'file_request', 'file_error'}:
            self.auxiliary(dict(type='control_message', session=session, message=message))
            return
        if kind == 'enter':
            resuming = self.state == 'standby' and session is self.session and self.flow_matches(message, session)
            if resuming:
                self.backend.cursor_hidden(False)
            if (not self.available or self.backend.keys or self.backend.buttons
                    or (self.state != 'local' and not resuming)):
                if resuming:
                    self.release(False)
                reply = {'type': 'release'}
                if message.get('flow'):
                    reply['flow'] = message['flow']
                session.send(reply)
                if session is self.session and self.state == 'pending' and not self.flow:
                    self.release(True, text_cancel='send')
                return
            if supports(session, 'multi-v1') and not message.get('flow'):
                return
            self.session, self.flow = session, message.get('flow') if supports(session, 'multi-v1') else None
            # Serialize acquisition with the final settings write, before even syncing modifiers.
            with self.settings.lock:
                self.input_epoch += 1
                self.state, self.route_edge = 'receiving', None
                master = self.settings.get('remote_actions_enabled')
                rules = self.settings.get('remote_actions') if master else ()
            self._clear_incoming_text()
            self.peer_available = self.availability.get(key, False)
            self.controller = False
            self.incoming_edge = OPPOSITE[message['edge']]
            screen = self.backend.screen_info()
            self.remote_position = (native(message['point'], screen) if message.get('point')
                                    and supports(session, 'monitors-v1') else
                                    project(entry_point(self.incoming_edge, message['position'], self.backend.bounds()), screen))
            self.typing_until = 0
            self.post_remote_position()
            if message.get('locks'):
                try:
                    self.backend.sync_locks(message['locks'])
                except OSError:
                    pass
            modifiers = message.get('modifiers') or []
            if modifiers and self.settings.get('swap_ctrl_meta', False):
                modifiers = [{224: 227, 227: 224, 228: 231, 231: 228}.get(c, c) for c in modifiers]
            self.remote_actions.reset(rules, modifiers, enabled=master)
            diagnostics.record('receiving', peer_id=key, master_enabled=master, modifiers=sorted(modifiers))
            try:
                self.backend.sync_modifiers(modifiers)
            except OSError:
                pass
            self.send({'type': 'entered'})
            return
        active = session is self.session or self.controller and self.participants.get(key) is session
        valid_flow = active and self.flow_matches(message, session)
        if (kind in ('key', 'button') and candidate(kind, message[kind])
                and (not valid_flow or self.state != 'receiving' or not self.available)):
            diagnostics.record('receive_ignored', peer_id=key, state=self.state,
                               reason='inactive_session' if not active else (
                                   'flow_mismatch' if not valid_flow else 'not_receiving_or_blocked'),
                               **trigger_fields(kind, message[kind]))
        if not valid_flow:
            return
        # An edge reply can cross a later key press (or a complete double tap)
        # in flight. Only the controller can tell if the triggering move is current.
        if kind in {'route', 'return'} and 'input_revision' in message:
            if (not self.controller or self.state != 'sending' or session is not self.session
                    or message['input_revision'] != self.input_revision
                    or self.backend.keys or self.backend.buttons):
                self.ignored_edge_requests += 1
                return
        if kind in {'release', 'return'}:
            ratio = message.get('position') if kind == 'return' else None
            layout = self.layout()
            if ratio is not None and self.controller and layout and not self.flow:
                mapped = neighbor(layout['nodes'], key, OPPOSITE[self.handoff_side], ratio)
                ratio = mapped[1] if mapped and mapped[0] == self.local_id else self.handoff_ratio
            self.release(self.controller, return_ratio=ratio)
        elif kind == 'standby' and self.state == 'receiving':
            self.remote_actions.reset()
            self.state = 'standby'
            self._clear_incoming_text()
            self.backend.release_all()
            self.backend.cursor_hidden(True)
        elif kind == 'route':
            self.route(message, session)
        elif kind == 'clipboard_action' and self.state == 'receiving':
            self.backend.release_all()
            self.auxiliary(dict(type='clipboard_action', action=message['action'], session=session, flow=self.flow))
        elif kind == 'entered':
            if self.state == 'pending' and self.available:
                self.handoff_durations.append(round(max(0, self.clock()-self.pending_since)*1000, 3))
                self.state = 'sending'
                diagnostics.record('sending', peer_id=key)
                buffered, self.pending_events = self.pending_events, []
                for event in buffered:
                    self.send(event)
            else:
                self.send({'type': 'release'})
        elif self.state == 'receiving' and self.available:
            self.activity(message)
            if kind == 'move':
                self.remote_move(message['dx'], message['dy'], message.get('input_revision'))
            elif kind == 'key':
                code = message['key']
                if self.settings.get('swap_ctrl_meta', False):
                    code = {224: 227, 227: 224, 228: 231, 231: 228}.get(code, code)
                if not self._intercept_action(session, kind, code, message['down']):
                    self.backend.key(code, message['down'])
            elif kind == 'text':
                for unit in self._incoming_text_units(message.get('unit'), session):
                    self.backend.text_unit(unit)
            elif kind == 'button':
                if self._intercept_action(session, kind, message['button'], message['down']):
                    return
                if self.remote_position != self.posted_position:
                    self.post_remote_position()
                self.backend.button_at(message['button'], message['down'], self.remote_position)
            elif kind == 'scroll':
                self._restore_action_modifiers()
                if self.remote_position != self.posted_position:
                    self.post_remote_position()
                self.backend.scroll(message['dx'], message['dy'])

    def route(self, message, session):
        layout = self.layout()
        if not self.controller or self.state != 'sending' or session is not self.session or not layout:
            return
        mapped = self.crossing(peer_id(session), message['edge'], message['point']) if message.get('point') else None
        target = mapped[:2] if mapped else neighbor(layout['nodes'], peer_id(session), message['edge'], message['position'])
        if message.get('point') and not mapped:
            return
        if not target or target[0] != message['target']:
            return
        key, ratio = target
        if key == self.local_id:
            self.release(True, return_edge=OPPOSITE[message['edge']], return_ratio=ratio,
                         return_point=mapped[2] if mapped else None)
            return
        destination = self.sessions.get(key)
        if not destination or not supports(destination, 'multi-v1') or not self.availability.get(key):
            return
        self.send({'type': 'standby'})
        self.participants[key] = destination
        self.begin(destination, message['edge'], ratio, keep_capture=True, point=mapped[2] if mapped else None)

    def post_remote_position(self):
        self.backend.move(*self.remote_position)
        self.posted_position = self.remote_position

    def remote_move(self, dx, dy, input_revision=None):
        if self.state != 'receiving':
            return
        speed = self.settings.get('sensitivity')
        x, y = self.remote_position
        screen = self.backend.screen_info()
        x, y = project((x+dx*speed, y+dy*speed), screen)
        trace.record('receive_move', dx=dx, dy=dy, x=x, y=y, previous_x=self.remote_position[0],
                     previous_y=self.remote_position[1])
        bounds = self.backend.monitor_at((x, y)) if self.layout() else self.backend.bounds()
        # Even a same-position Quartz mouseMoved can wake a cursor hidden by
        # typing. Edge pressure still needs routing, and drags need delivery.
        self.remote_position = x, y
        distance = max(abs(x - self.posted_position[0]), abs(y - self.posted_position[1]))
        if self.backend.injected_buttons or distance and (distance > 1 or self.clock() >= self.typing_until):
            self.post_remote_position()
        elif distance:
            # Keep the exact target. A reversal cancels jitter, further motion,
            # a click, or the end of the typing window delivers a fine adjustment.
            trace.record('typing_move_deferred', x=x, y=y)
        else:
            self.stationary_moves_skipped += 1
        layout = self.layout()
        candidates = []
        for side in self.edge_candidates((x, y), bounds):
            outward = {'left': dx < 0, 'right': dx > 0, 'top': dy < 0, 'bottom': dy > 0}[side]
            ratio = self.edge_ratio(side, (x, y), self.backend.bounds())
            mapped = self.crossing(self.local_id, side, normalized((x, y), screen))
            target = mapped[:2] if mapped else None
            if outward and (target if layout else side == self.incoming_edge):
                candidates.append((side, ratio, target))
        if len(candidates) == 1 and not (self.backend.keys or self.backend.buttons
                                        or self.backend.injected_keys or self.backend.injected_buttons):
            side, ratio, target = candidates[0]
            contact = (side, target[0] if target else '', input_revision)
            if self.route_edge != contact:
                self.route_edge = contact
                if layout and self.flow:
                    message = dict(type='route', edge=side, position=ratio, target=target[0])
                    if supports(self.session, 'monitors-v1'):
                        message['point'] = normalized((x, y), screen)
                elif side == self.incoming_edge:
                    message = dict(type='return', position=ratio)
                else:
                    return
                if input_revision is not None:
                    message['input_revision'] = input_revision
                self.send(message)
                # Revised senders confirm both kinds of request with release
                # (or standby). Legacy two-machine returns complete immediately.
                if message['type'] == 'return' and input_revision is None:
                    self.release(False)
        else:
            self.route_edge = None

    def status(self):
        health = self.health()
        if not self.health_transitions or self.health_transitions[-1]['blocker'] != health['blocker']:
            self.health_transitions.append(dict(blocker=health['blocker'], at=round(self.clock(), 3)))
        self.backend.switch_shortcut_enabled = bool(self.available and (self.peer_available or any(self.availability.values())))
        state = dict(state=self.state, game=self.game, manual_game=self.manual_game, auto_reason=self.auto_reason,
                     paused=self.paused, system_blocked=self.system_blocked,
                     elevated=bool(self.backend and self.backend.is_elevated()),
                     elevated_foreground=self.elevated_foreground,
                     connected=bool(self.session), peer_name=self.session.peer_name if self.session else '',
                     peer_available=self.peer_available, ready=bool(self.backend and self.backend.ready()),
                     error=self.error or (self.backend.error if self.backend else ''), active_peer=peer_id(self.session),
                     peers=len(self.sessions), native_paste_ready=self.paste_ready.get(peer_id(self.session), False),
                     text_notice=self.text_notice, text_unsupported_dropped=self.text_unsupported_dropped)
        if state != self.last_status:
            if self.last_status is None or state['state'] != self.last_status['state']:
                trace.record('state', state=self.state, captured=self.backend.captured)
            self.last_status = state
            self.notify(state)

    def stop(self):
        self.command('stop')
        if self.thread:
            self.thread.join(2)
        self.backend.stop()
