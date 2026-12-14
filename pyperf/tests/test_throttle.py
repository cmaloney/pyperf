import unittest

import pyperf
from pyperf import _throttle
from pyperf._cli import format_checks, format_result_value


def create_bench(*runs):
    benchmark_runs = []
    for clock, limit in runs:
        metadata = {"name": "bench", "loops": 1}
        if clock:
            metadata["cpu_clock_mhz"] = clock
        if limit:
            metadata["cpu_limit"] = limit
        benchmark_runs.append(pyperf.Run([1.0, 1.0, 1.0], metadata=metadata,
                                         collect_metadata=False))
    return pyperf.Benchmark(benchmark_runs)


class ThrottleTests(unittest.TestCase):
    def test_steady(self):
        bench = create_bench((2900, None), (2600, None), (None, None))
        self.assertEqual(_throttle.find_throttled(bench), [])
        self.assertEqual(_throttle.format_warning(bench), [])
        self.assertNotIn("THROTTLED", format_result_value(bench))

    def test_clock_drop(self):
        bench = create_bench((2900, None), (1590, None), (2900, None))
        self.assertEqual(_throttle.find_throttled(bench),
                         [(2, 1590, "clock at 1590 MHz, 55% of 2900 MHz")])
        self.assertIn("WARNING: the CPU was throttled during the benchmark",
                      format_checks(bench))
        self.assertIn("THROTTLED", format_result_value(bench))

    def test_limit_reported_by_the_os(self):
        bench = create_bench((2900, None), (None, "thermal state: serious"))
        self.assertEqual(_throttle.find_throttled(bench),
                         [(2, None, "thermal state: serious")])

    def test_outside_reference(self):
        bench = create_bench((1590, None), (1590, None))
        self.assertEqual(_throttle.find_throttled(bench), [])
        self.assertEqual(len(_throttle.find_throttled(bench, reference=2900)), 2)


if __name__ == "__main__":
    unittest.main()
