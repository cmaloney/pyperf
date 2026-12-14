"""Judge whether benchmark runs were throttled, from their metadata.

cpu_clock_mhz  effective CPU clock while the run's values were measured
cpu_limit      what the OS reported, if it said the CPU was being held back

A run is throttled if it has cpu_limit, or if its clock is below CLOCK_RATIO
of the fastest run it is compared with.  The second test matters: firmware
power limits usually lower the clock without reporting anything.
"""

CLOCK_RATIO = 0.85
LABEL = "THROTTLED"


def max_clock(bench):
    clocks = [run.get_metadata().get("cpu_clock_mhz") for run in bench.get_runs()]
    return max(filter(None, clocks), default=None)


def find_throttled(bench, reference=None):
    """Return [(run_number, clock_or_None, reason)] for the throttled runs.

    Runs are numbered from 1, calibration runs included.  The reference clock is
    the fastest run of the benchmark, or *reference* if that is higher.
    """
    reference = max(filter(None, (reference, max_clock(bench))), default=None)
    found = []
    for number, run in enumerate(bench.get_runs(), 1):
        metadata = run.get_metadata()
        clock = metadata.get("cpu_clock_mhz")
        if "cpu_limit" in metadata:
            found.append((number, clock, metadata["cpu_limit"]))
        elif clock and reference and clock < CLOCK_RATIO * reference:
            found.append((number, clock, "clock at %s MHz, %.0f%% of %s MHz"
                          % (clock, 100 * clock / reference, reference)))
    return found


def format_warning(bench):
    """Lines of the end of benchmark warning, or an empty list."""
    found = find_throttled(bench)
    if not found:
        return []
    worst = min(found, key=lambda item: item[1] or float("inf"))
    return ["WARNING: the CPU was throttled during the benchmark",
            "* %s of %s runs throttled; worst: %s"
            % (len(found), bench.get_nrun(), worst[2]),
            "",
            ("Results from throttled runs are not comparable. Let the machine cool "
             "down, stop other load and check the power settings, then rerun.")]
