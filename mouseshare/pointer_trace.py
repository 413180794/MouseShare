"""Opt-in local cursor diagnostics. Input callbacks only append to a bounded buffer."""
import collections
import json
import os
import threading
import time


class PointerTrace:
    def __init__(self, capacity=32768, file_limit=4 * 1024 * 1024):
        self.pending = collections.deque(maxlen=capacity)
        self.lock = threading.Lock()
        self.file_limit = file_limit
        self.path = None
        self.dropped = 0

    def enable(self, directory):
        self.path = directory / 'pointer-events.jsonl'
        self.record('trace_start', pid=os.getpid())

    def record(self, event, **fields):
        if self.path is None:
            return
        with self.lock:
            if len(self.pending) == self.pending.maxlen:
                self.dropped += 1
            self.pending.append(dict(wall_ms=time.time_ns() // 1_000_000,
                                     mono_ns=time.monotonic_ns(), event=event, **fields))

    def flush(self):
        if self.path is None:
            return
        with self.lock:
            rows = list(self.pending)
            self.pending.clear()
            dropped, self.dropped = self.dropped, 0
        if dropped:
            rows.insert(0, dict(event='trace_loss', count=dropped))
        if not rows:
            return
        try:
            if self.path.exists() and self.path.stat().st_size >= self.file_limit:
                self.path.replace(self.path.with_suffix('.previous.jsonl'))
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'a', encoding='utf-8') as stream:
                for row in rows:
                    stream.write(json.dumps(row, separators=(',', ':')) + '\n')
        except OSError:
            with self.lock:
                self.dropped += len(rows)


trace = PointerTrace()
