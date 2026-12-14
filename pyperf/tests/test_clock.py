import ctypes
import sys
import time
import unittest
from unittest import mock

from pyperf import _clock
from pyperf._clock import ClockRecorder, open_clock


class FakeClock:
    def __init__(self, *readings):
        self.readings = list(readings)

    def start(self):
        pass

    def stop(self):
        return self.readings.pop(0)


def record(clock, count):
    recorder = ClockRecorder(clock)
    for _ in range(count):
        with recorder:
            pass
    metadata = {"cpu_clock_mhz": 1, "cpu_limit": "stale"}
    recorder.update_metadata(metadata)
    return metadata


class ClockRecorderTests(unittest.TestCase):
    def test_median_and_limit(self):
        clock = FakeClock((3000, None), (2000, "limited"), (2900, None), (None, None))
        self.assertEqual(record(clock, 4),
                         {"cpu_clock_mhz": 2900, "cpu_limit": "limited"})

    def test_no_clock(self):
        self.assertEqual(record(False, 2), {})

    def test_unsupported_platform(self):
        with self.assertRaises(OSError):
            open_clock("plan9")


def measure(cls, before, after):
    """Run a clock's arithmetic on two fake counter readings."""
    clock = cls.__new__(cls)
    with mock.patch.object(clock, "_read", side_effect=[before, after]):
        clock.start()
        return clock.stop()


class WindowsClockTests(unittest.TestCase):
    def measure(self, performance, limit=100.0, busy=100.0):
        return measure(_clock.WindowsClock, (1.0, None, None, None, None),
                       (1.1, 800.0, performance, limit, busy))

    def test_clock(self):
        self.assertEqual(self.measure(362.5), (2900.0, None))

    def test_limit(self):
        self.assertEqual(self.measure(362.5, limit=70.0),
                         (2900.0, "Windows limits performance to 70%"))

    def test_idle_machine(self):
        self.assertEqual(self.measure(362.5, busy=0.0), (None, None))


class LinuxClockTests(unittest.TestCase):
    def test_perf_event_attr_size(self):
        self.assertEqual(ctypes.sizeof(_clock._PerfEventAttr), 64)

    def test_clock(self):
        self.assertEqual(measure(_clock.LinuxClock, (0, 1.0, 5), (300_000_000, 1.1, 5)),
                         (mock.ANY, None))
        mhz, limit = measure(_clock.LinuxClock, (0, 1.0, 5), (300_000_000, 1.1, 7))
        self.assertAlmostEqual(mhz, 3000)
        self.assertEqual(limit, "CPU thermal throttling events")

    def test_too_little_cpu_time(self):
        self.assertEqual(measure(_clock.LinuxClock, (0, 1.0, 0), (1000, 1.001, 0)),
                         (None, None))


class MacClockTests(unittest.TestCase):
    def test_struct_layout(self):
        # struct rusage_info_v6 from <sys/resource.h>
        self.assertEqual(ctypes.sizeof(_clock._RUsageInfo), 464)
        self.assertEqual(_clock._RUsageInfo.user_ptime.offset, 304)
        self.assertEqual(_clock._RUsageInfo.pcycles.offset, 328)

    def test_clock(self):
        mhz, limit = measure(_clock.MacClock, (1, 0.5, 0), (350_000_001, 0.6, 1))
        self.assertAlmostEqual(mhz, 3500)
        # moderate pressure is not a limit
        self.assertIsNone(limit)

    def test_thermal_pressure(self):
        mhz, limit = measure(_clock.MacClock, (1, 0.5, 0), (350_000_001, 0.6, 2))
        self.assertAlmostEqual(mhz, 3500)
        self.assertEqual(limit, "macOS thermal pressure: heavy")

    def test_only_on_efficiency_cores(self):
        # No reading, rather than the slower E-core clock
        self.assertEqual(measure(_clock.MacClock, (5, 0.5, 0), (5, 0.5, 0)),
                         (None, None))

    @mock.patch("platform.machine", return_value="x86_64")
    def test_intel(self, machine):
        with self.assertRaises(OSError):
            _clock.MacClock()

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_real_clock(self):
        try:
            clock = _clock.MacClock()
        except OSError as exc:
            self.skipTest(str(exc))
        clock.start()
        deadline = time.monotonic() + 0.1
        while time.monotonic() < deadline:
            pass
        mhz, limit = clock.stop()
        if mhz is not None:
            self.assertTrue(500 < mhz < 10_000, mhz)


if __name__ == "__main__":
    unittest.main()
