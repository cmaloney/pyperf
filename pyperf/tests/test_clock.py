import ctypes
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
    def test_struct_size(self):
        self.assertEqual(ctypes.sizeof(_clock._RUsageInfo), 464)
        # size of rusage_info_v4
        self.assertEqual(_clock._RUsageInfo.flags.offset, 296)

    def test_without_performance_cores(self):
        mhz, limit = measure(_clock.MacClock, (0, 1.0, 0, 0, 0),
                             (300_000_000, 1.1, 0, 0, 1))
        self.assertAlmostEqual(mhz, 3000)
        self.assertIsNone(limit)

    def test_performance_cores_only(self):
        mhz, limit = measure(_clock.MacClock, (0, 1.0, 1, 0.5, 0),
                             (500_000_000, 1.2, 350_000_001, 0.6, 2))
        self.assertAlmostEqual(mhz, 3500)
        self.assertEqual(limit, "macOS thermal state: serious")

    def test_only_on_efficiency_cores(self):
        self.assertEqual(measure(_clock.MacClock, (0, 1.0, 9, 0.5, 0),
                                 (500_000_000, 1.2, 9, 0.5, 0)), (None, None))


if __name__ == "__main__":
    unittest.main()
