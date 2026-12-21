"""Backoff must grow while radiod never confirms a channel (the channel opens
lazily inside frames()), and reset only once a frame has actually arrived."""

import threading
import unittest
from pathlib import Path

from hf_tec.core.daemon import _PipelineWorker


class _RecEvent(threading.Event):
    """Record each backoff wait; stop the worker after ``limit`` waits."""

    def __init__(self, limit):
        super().__init__()
        self.waits = []
        self._limit = limit

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self._limit:
            self.set()
            return True
        return False


class _Pipeline:
    """frames() yields ``script[attempt]`` frames, then raises."""

    def __init__(self, script):
        self._script = script
        self.attempt = 0
        self.source = self

    def frames(self):
        n = self._script[min(self.attempt, len(self._script) - 1)]
        self.attempt += 1
        for i in range(n):
            yield i
        raise TimeoutError("channel not verified")

    def process_frame(self, _f):
        pass

    def close(self):
        pass


def _run(script, limit):
    ev = _RecEvent(limit)
    p = _Pipeline(script)
    _PipelineWorker(pipeline_factory=lambda: p, name="t", stop_event=ev)._run()
    return ev.waits


class TestBackoff(unittest.TestCase):
    def test_grows_and_caps_without_frames(self):
        waits = _run([0], 9)
        self.assertEqual(waits, [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0])

    def test_resets_to_base_after_a_frame(self):
        # two empty failures, one attempt that delivers frames, then empty again
        waits = _run([0, 0, 3, 0, 0], 5)
        self.assertEqual(waits, [2.0, 4.0, 2.0, 4.0, 8.0])


class TestUnitStartLimit(unittest.TestCase):
    def test_recorder_unit_has_start_limit(self):
        unit = Path(__file__).resolve().parents[1] / "systemd" / "hf-tec@.service"
        head = unit.read_text().split("[Service]")[0]
        self.assertIn("StartLimitIntervalSec=300", head)
        self.assertIn("StartLimitBurst=10", head)


if __name__ == "__main__":
    unittest.main()
