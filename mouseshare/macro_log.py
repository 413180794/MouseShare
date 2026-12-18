"""Opt-in local diagnostic log for Windows macro trigger and injected key events.

Input hook callbacks only append to a bounded in-memory buffer; disk I/O
happens exclusively on periodic flushes and shutdown. Disabled by default.
"""
import collections
import json
import os
import threading
import time
from pathlib import Path

from .diagnostics import BUTTONS, KEYS
from .input.keymap import TRIGGER_BUTTONS, TRIGGER_KEYS

_SAFE_LABELS = ({name for hid, name in TRIGGER_KEYS.values() if hid in KEYS}
                | {name for button, name in TRIGGER_BUTTONS.values() if button in BUTTONS})


class MacroDiagLog:
    def __init__(self, capacity=4096, file_limit=2 * 1024 * 1024):
        self.pending = collections.deque(maxlen=capacity)
        self.lock = threading.Lock()
        self.file_limit = file_limit
        self.path: Path | None = None
        self.enabled = False
        self.dropped = 0

    def configure(self, enabled: bool, directory: Path | None = None, *,
                  forward_injected: bool = False, passthrough_triggers=()):
        enabled = bool(enabled)
        if not enabled:
            if self.enabled:
                self.record("diag_stop")
                self.flush()
            self.enabled = False
            self.path = None
            return
        if directory is None:
            return
        target = Path(directory) / "macro-diagnostics.log"
        restarting = not self.enabled or self.path != target
        self.path = target
        self.enabled = True
        if restarting:
            self.record(
                "diag_start",
                pid=os.getpid(),
                forward_injected=bool(forward_injected),
                passthrough_triggers=[label for label in passthrough_triggers or ()
                                      if isinstance(label, str) and label in _SAFE_LABELS],
            )

    def record(self, event: str, **fields):
        if not self.enabled or self.path is None:
            return
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "mono_ms": time.monotonic_ns() // 1_000_000,
            "event": event,
            **fields,
        }
        with self.lock:
            if len(self.pending) == self.pending.maxlen:
                self.dropped += 1
            self.pending.append(entry)

    def flush(self):
        path = self.path
        if path is None:
            return
        with self.lock:
            rows = list(self.pending)
            self.pending.clear()
            dropped, self.dropped = self.dropped, 0
        if dropped:
            rows.insert(0, {"event": "diag_loss", "count": dropped})
        if not rows:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size >= self.file_limit:
                path.replace(path.with_suffix(".previous.log"))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            with self.lock:
                self.dropped += len(rows)


macro_log = MacroDiagLog()
