"""Bounded, best-effort wall-clock attribution; never price/receipt authority."""
from __future__ import annotations

import json
import math
import threading
import time


class BoundedPhaseTiming:
    """At most one observation per 30 seconds per caller, no value/secret fields."""
    def __init__(self, logger, label, phases, *, clock=time.monotonic):
        self.logger = logger
        self.label = label
        self.phases = tuple(phases)
        self.clock = clock
        self._lock = threading.Lock()
        self._last_sample = float("-inf")

    def start(self, phase):
        return _Observation(self, phase)

    def _now(self):
        try:
            value = self.clock()
            return value if math.isfinite(value) else None
        except Exception:
            return None

    def _emit(self, record, now):
        try:
            if now is None:
                return
            with self._lock:
                if now-self._last_sample < 30:
                    return
                self._last_sample = now
            self.logger.info("%s | %s", self.label,
                             json.dumps(record, allow_nan=False, sort_keys=True))
        except Exception:
            pass  # Diagnostics cannot override an unavailable or valid result.


class _Observation:
    def __init__(self, sink, phase):
        self.sink = sink
        self.started = self.previous = sink._now()
        self.phase = phase
        self.elapsed = dict.fromkeys(sink.phases)

    @staticmethod
    def _ms(start, end):
        if start is not None and end is not None:
            value = (end-start)*1000
            if math.isfinite(value) and value >= 0:
                return round(value, 3)
        return None

    def _record(self, now):
        if self.phase in self.elapsed:
            self.elapsed[self.phase] = self._ms(self.previous, now)

    def enter(self, phase):
        now = self.sink._now()
        self._record(now)
        self.previous, self.phase = now, phase

    def finish(self, status, *, connection_reused=None):
        now = self.sink._now()
        self._record(now)
        record = {"status": status, "phase_ms": self.elapsed,
                  "total_ms": self._ms(self.started, now),
                  "execution_impact": "NONE", "scope": "before_timing_log"}
        if connection_reused is not None:
            record["connection_reused"] = connection_reused
        self.sink._emit(record, now)
