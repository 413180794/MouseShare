"""One frozen plan, one paired control session, one local approval on the receiver."""
from dataclasses import dataclass, field
import os
import re
import secrets
import sys

from .engine import Engine, supports
from .i18n import tr

FEATURE = "macro-arrows-v1"
TAPS = {"L": 80, "R": 79}


def valid_plan(plan):
    return isinstance(plan, str) and bool(re.fullmatch("[LR.]{1,16}", plan)) and plan.strip(".") != ""


def valid_macro(message):
    if message.get("type") != "macro" or not isinstance(message.get("id"), str):
        return False
    if not re.fullmatch("[a-f0-9]{32}", message["id"]):
        return False
    fields = {"type", "id", "op"}
    op = message.get("op")
    if op == "offer":
        return set(message) == fields | {"plan"} and valid_plan(message["plan"])
    if op in ("next", "confirm"):
        return (set(message) == fields | {"nonce"} and isinstance(message["nonce"], str)
                and bool(re.fullmatch("[a-f0-9]{32}", message["nonce"])))
    return set(message) == fields and op in ("stop", "done")


@dataclass
class Run:
    session: object
    request: str
    plan: str
    phase: str
    expires: float
    # Never authorize using a potentially reused peer-supplied request ID.
    local_id: str = field(default_factory=lambda: secrets.token_hex(16))
    index: int = 0
    focus: tuple | int | None = None
    own_windows: frozenset = frozenset()
    confirmed: set = field(default_factory=set)
    check_at: float = 0
    due: float = 0
    nonce: str = ""


class MacroEngine(Engine):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current = None

    def report(self, text):
        run = self.current
        self.auxiliary(dict(type="macro_status", text=text, request=run.local_id if run else "",
                            approve=bool(run and run.phase == "review")))

    def finish(self, text=None, reply="stop"):
        run, self.current = self.current, None
        if run:
            if reply:
                run.session.send(dict(type="macro", id=run.request, op=reply))
            self.report(text or tr("已停止，后续步骤已取消"))

    def release(self, *args, **kwargs):
        self.finish()
        super().release(*args, **kwargs)

    def eligible(self, session):
        return (not self.stopped and self.state == "local" and self.available and session and session.connected
                and not session.stopped.is_set() and self.sessions.get(session.peer_id) is session
                and supports(session, FEATURE) and self.availability.get(session.peer_id)
                and session.peer_id in self.settings.get("peers"))

    def handle_command(self, event):
        action = event["action"]
        run = self.current
        if action == "macro_offer":
            if run:
                return
            session, plan = event["session"], event["plan"]
            if not valid_plan(plan):
                self.report(tr("请添加至少一个方向键"))
                return
            if not self.eligible(session):
                self.report(tr("请确认双方均支持跨屏宏，已配对、连接、启用共享并各自控制本机"))
                return
            self.current = Run(session, secrets.token_hex(16), plan, "sending", self.clock() + 30)
            if session.send(dict(type="macro", op="offer", id=self.current.request, plan=plan)):
                self.report(tr("等待对方在跨屏宏页确认并点选目标窗口（30 秒）"))
            else:
                self.finish()
        elif action in ("macro_stop", "macro_approve"):
            if not run or event["request"] != run.local_id:
                return
            if action == "macro_stop" or self.clock() >= run.expires or not self.eligible(run.session):
                self.finish()
            elif run.phase == "review":
                run.own_windows = event.get("own_windows", frozenset())
                run.phase = "select"
                self.report(tr("请在目标窗口单击左键，按 Esc 取消"))
        else:
            super().handle_command(event)

    def receive(self, message, session=None):
        if message["type"] != "macro":
            if message["type"] == "enter":
                self.finish()
            return super().receive(message, session)
        if not supports(session, FEATURE) or not valid_macro(message):
            return
        run, op, request = self.current, message["op"], message["id"]
        now = self.clock()
        if op == "offer":
            if run or not self.eligible(session):
                session.send(dict(type="macro", id=request, op="stop"))
                return
            self.current = Run(session, request, message["plan"], "review", now + 30)
            self.report(tr("{peer} · {fingerprint} 请求执行  {steps}", peer=session.peer_name,
                           fingerprint=session.peer_id[:8], steps=display(message["plan"])))
            return
        if not run or run.session is not session or run.request != request:
            return
        if op == "stop":
            self.finish(tr("对方已停止或拒绝，执行结果未确认"), None)
        elif not self.eligible(session) or now >= run.expires:
            self.finish()
        elif run.phase == "sending" and op == "next" and run.index < len(run.plan):
            if not run.index:
                run.expires = now + 15
            if message["nonce"] in run.confirmed:
                self.finish()
                return
            run.confirmed.add(message["nonce"])
            run.index += 1
            if session.send(dict(type="macro", op="confirm", id=request, nonce=message["nonce"])):
                self.report(tr("对方已请求第 {i} / {total} 步", i=run.index, total=len(run.plan)))
            else:
                self.finish()
        elif run.phase == "sending" and op == "done" and run.index == len(run.plan):
            self.finish(tr("对方已回执，全部步骤已提交"), None)
        elif run.phase == "waiting" and op == "confirm" and run.nonce == message["nonce"]:
            run.nonce = ""
            self.apply_step(run)
        else:
            self.finish()

    def physical(self, event):
        run = self.current
        if run and event.get("key") == 41 and event.get("down"):
            self.finish()
        elif run and run.phase not in ("sending", "review"):
            if self.clock() >= run.expires or not self.eligible(run.session):
                self.finish()
                return super().physical(event)
            kind = event["type"]
            if kind == "button" and (event.get("_injected") or event.get("_synthetic")):
                self.finish()
            elif kind == "button" and event["button"] == 1 and run.phase in ("select", "pressed"):
                if event["down"]:
                    run.phase = "pressed"
                elif run.phase == "pressed":
                    run.focus = self.backend.focus_token()
                    if not run.focus or run.focus in run.own_windows or (
                            isinstance(run.focus, tuple)
                            and run.focus[0 if sys.platform == "darwin" else 1] == os.getpid()):
                        self.finish(tr("请选择 MouseShare 以外的窗口"))
                    else:
                        run.phase, run.due = "ready", self.clock() + 0.4
            elif kind == "scroll" or event.get("down"):
                self.finish()
        super().physical(event)

    def target_safe(self, run):
        backend = self.backend
        return (run.focus and backend.desktop_active() and not backend.foreground_elevated()[0]
                and backend.focus_token() == run.focus and not backend.buttons and not backend.keys
                and not backend.macro_modifiers_held() and not backend.injected_keys
                and not backend.injected_buttons)

    def tick(self):
        super().tick()
        run, now = self.current, self.clock()
        if not run:
            return
        if now >= run.expires or not self.eligible(run.session):
            self.finish(tr("已超时或连接不可用，执行结果未确认"))
            return
        if run.focus and now >= run.check_at:
            run.check_at = now + 0.05
            if not self.target_safe(run):
                self.finish(tr("窗口、输入状态或连接已变化，已停止"))
                return
        if run.phase == "ready" and now >= run.due:
            if now - run.due > 0.7:
                self.finish()
                return
            if not run.index:
                run.expires = now + 15
            run.phase, run.nonce, run.due = "waiting", secrets.token_hex(16), now + 0.7
            if not run.session.send(dict(type="macro", id=run.request, op="next", nonce=run.nonce)):
                self.finish()
        elif run.phase == "waiting" and now >= run.due:
            self.finish()

    def apply_step(self, run):
        # Never hold a key across a network operation or a timer. All work runs on input-owner.
        backend = self.backend
        key = TAPS.get(run.plan[run.index])
        with backend.inject_lock:
            if (not self.target_safe(run)
                    or self.clock() >= min(run.due, run.expires) or not self.eligible(run.session)):
                self.finish(tr("窗口、输入状态或连接已变化，已停止"))
                return
            if key:
                try:
                    backend.key(key, True)
                finally:
                    backend.key(key, False)
        run.index += 1
        if run.index == len(run.plan):
            self.finish(tr("已向目标窗口提交全部步骤"), "done")
        else:
            run.phase, run.due = "ready", self.clock() + 0.6


def display(plan):
    return "  ".join({"L": "←", "R": "→", ".": tr("等待")}[step] for step in plan)
