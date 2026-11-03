"""Temporary bounded CPU sampling: code locations only, never frame locals."""
from __future__ import annotations

import gc
import json
import logging
import sys
import threading
import time
from collections import Counter

logger = logging.getLogger(__name__)


class LoopProbe:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.ident = threading.get_ident()
        self.starts: dict[int, float] = {}
        self.pauses: list[tuple[int, float]] = []
        self.thread = threading.Thread(target=self.run, name="api-loop-probe", daemon=True)

    def gc_pause(self, phase: str, info: dict[str, int]) -> None:
        generation = info["generation"]
        if phase == "start":
            self.starts[generation] = time.perf_counter()
        elif generation in self.starts:
            elapsed = time.perf_counter() - self.starts.pop(generation)
            if elapsed >= 0.01 and len(self.pauses) < 20:
                self.pauses.append((generation, round(elapsed * 1000, 2)))

    def run(self) -> None:
        counts: Counter[str] = Counter()
        deadline = time.monotonic() + 600
        report = time.monotonic() + 30
        while not self.stop.wait(0.01) and time.monotonic() < deadline:
            frame = sys._current_frames().get(self.ident)
            locations: list[str] = []
            while frame is not None and len(locations) < 16:
                code = frame.f_code
                locations.append(f"{code.co_filename.rsplit('/', 1)[-1]}:{code.co_name}:{frame.f_lineno}")
                frame = frame.f_back
            key = ">".join(locations)
            if locations and not locations[0].startswith("selectors.py:"):
                if key in counts or len(counts) < 512:
                    counts[key] += 1
            if time.monotonic() >= report:
                logger.warning("api_loop_probe %s", json.dumps({"stacks": counts.most_common(24), "gc_pauses": self.pauses}))
                counts.clear()
                self.pauses.clear()
                report = time.monotonic() + 30
        logger.warning("api_loop_probe_finished")

    def __enter__(self) -> LoopProbe:
        gc.callbacks.append(self.gc_pause)
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.thread.join(timeout=1)
        gc.callbacks.remove(self.gc_pause)
