"""Record the effective CPU clock while benchmark values are measured.

Counters are only read before and after each value, so there is no sampling
thread and nothing runs while the benchmark is being timed.  No administrator
rights are needed.

Each operating system has a Clock subclass below.  It raises OSError if the
machine can't provide readings.

Run "python -c 'from pyperf._clock import main; main()'" to check a machine.
"""
import ctypes
import glob
import os
import platform
import statistics
import struct
import sys
import time

# Shortest measurement which gives a usable clock reading
MIN_SECONDS = 0.02


class Clock:
    """Measure the CPU between start() and stop()."""

    def start(self):
        self._before = self._read()

    def stop(self):
        """Return (mhz, limit): the effective clock since start(), and what the
        OS says is holding the CPU back.  Either can be None."""
        return self._measure(self._before, self._read())

    def _read(self):
        """Read the counters."""
        raise NotImplementedError

    def _measure(self, before, after):
        """Turn two readings into (mhz, limit)."""
        raise NotImplementedError


def _cycles_to_mhz(cycles, seconds):
    if seconds < MIN_SECONDS or cycles <= 0:
        return None
    return cycles / seconds / 1e6


# --- Windows: performance counters (PDH), for the whole machine -------------

_PDH_FMT_DOUBLE = 0x00000200
# Without this flag PDH clamps percentages to 100, hiding turbo frequencies.
_PDH_FMT_NOCAP100 = 0x00008000


class _PdhValue(ctypes.Structure):
    # PDH_FMT_COUNTERVALUE
    _fields_ = [("status", ctypes.c_uint32), ("double", ctypes.c_double)]


class WindowsClock(Clock):
    # The clock only means something while the machine is executing: require
    # this many CPUs' worth of work.
    MIN_BUSY_CPUS = 0.8

    def __init__(self):
        pdh = ctypes.WinDLL("pdh.dll")
        handle, pointer = ctypes.c_void_p, ctypes.POINTER
        for name, argtypes in (
            ("PdhOpenQueryW", [ctypes.c_wchar_p, handle, pointer(handle)]),
            ("PdhAddEnglishCounterW", [handle, ctypes.c_wchar_p, handle, pointer(handle)]),
            ("PdhCollectQueryData", [handle]),
            ("PdhGetFormattedCounterValue",
             [handle, ctypes.c_uint32, handle, pointer(_PdhValue)]),
        ):
            function = getattr(pdh, name)
            function.argtypes = argtypes
            function.restype = ctypes.c_uint32
        self._pdh = pdh

        self._query = handle()
        self._check(pdh.PdhOpenQueryW(None, None, ctypes.byref(self._query)))
        self._counters = []
        for name in ("Processor Frequency", "% Processor Performance",
                     "% Performance Limit", "% Processor Time"):
            counter = handle()
            path = "\\Processor Information(_Total)\\" + name
            self._check(pdh.PdhAddEnglishCounterW(self._query, path, None,
                                                  ctypes.byref(counter)))
            self._counters.append(counter)

    @staticmethod
    def _check(status):
        if status:
            raise OSError("PDH error 0x%08X" % status)

    def _value(self, counter):
        value = _PdhValue()
        status = self._pdh.PdhGetFormattedCounterValue(
            counter, _PDH_FMT_DOUBLE | _PDH_FMT_NOCAP100, None, ctypes.byref(value))
        if status or value.status not in (0, 1):
            return None
        return value.double

    def _read(self):
        """(time, nominal MHz, % performance, % limit, % busy)

        The percentages cover the time since the previous call.
        """
        if self._pdh.PdhCollectQueryData(self._query):
            return (time.monotonic(), None, None, None, None)
        return (time.monotonic(), *map(self._value, self._counters))

    def _measure(self, before, after):
        now, base, performance, limit, busy = after
        mhz = None
        if (None not in (base, performance, busy) and now - before[0] >= MIN_SECONDS
                and busy / 100 * os.cpu_count() >= self.MIN_BUSY_CPUS):
            # "Processor Frequency" is the nominal clock, not the current one.
            mhz = base * performance / 100
        reason = None
        if limit is not None and limit < 99.5:
            reason = "Windows limits performance to %.0f%%" % limit
        return (mhz, reason)


# --- Linux: CPU cycles of this process / its CPU time -----------------------

# perf_event_open() system call numbers
_PERF_EVENT_OPEN = {"x86_64": 298, "aarch64": 241, "riscv64": 241,
                    "ppc64le": 319, "s390x": 331}
_PERF_TYPE_HARDWARE = 0
_PERF_COUNT_HW_CPU_CYCLES = 0
# perf_event_attr flag bits
_PERF_INHERIT = 1 << 1
_PERF_EXCLUDE_KERNEL = 1 << 5
_PERF_EXCLUDE_HV = 1 << 6

# Only Intel CPUs have these
_THROTTLE_COUNTS = "/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/*_throttle_count"


class _PerfEventAttr(ctypes.Structure):
    # First version of the structure (PERF_ATTR_SIZE_VER0), 64 bytes
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32),
                ("config", ctypes.c_uint64), ("sample_period", ctypes.c_uint64),
                ("sample_type", ctypes.c_uint64), ("read_format", ctypes.c_uint64),
                ("flags", ctypes.c_uint64), ("wakeup_events", ctypes.c_uint32),
                ("bp_type", ctypes.c_uint32), ("config1", ctypes.c_uint64)]


class LinuxClock(Clock):
    """Count user space cycles, which perf_event_paranoid=2 (the kernel
    default) still allows.  Threads and child processes created afterwards are
    counted too.  Fails without a hardware cycle counter, as in many virtual
    machines.
    """

    def __init__(self):
        number = _PERF_EVENT_OPEN.get(platform.machine())
        if number is None or sys.maxsize < 2**32:
            raise OSError("perf_event_open: unsupported architecture")
        attr = _PerfEventAttr(
            type=_PERF_TYPE_HARDWARE, size=ctypes.sizeof(_PerfEventAttr),
            config=_PERF_COUNT_HW_CPU_CYCLES,
            flags=_PERF_INHERIT | _PERF_EXCLUDE_KERNEL | _PERF_EXCLUDE_HV)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        # this process, any CPU, no group, no flags
        self._fd = libc.syscall(
            ctypes.c_long(number), ctypes.byref(attr), ctypes.c_int(0),
            ctypes.c_int(-1), ctypes.c_int(-1), ctypes.c_ulong(0))
        if self._fd < 0:
            error = ctypes.get_errno()
            raise OSError(error, "perf_event_open: %s" % os.strerror(error))
        self._throttle_paths = glob.glob(_THROTTLE_COUNTS)

    def _read(self):
        """(user space cycles, user CPU seconds, thermal throttle events)"""
        import resource
        cycles = struct.unpack("Q", os.read(self._fd, 8))[0]
        seconds = sum(resource.getrusage(who).ru_utime
                      for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))
        events = 0
        for path in self._throttle_paths:
            try:
                with open(path) as fp:
                    events += int(fp.read())
            except (OSError, ValueError):
                pass
        return (cycles, seconds, events)

    def _measure(self, before, after):
        cycles, seconds, events = (new - old for new, old in zip(after, before))
        reason = "CPU thermal throttling events" if events > 0 else None
        return (_cycles_to_mhz(cycles, seconds), reason)


# --- macOS: CPU cycles of this process / its CPU time -----------------------

_RUSAGE_INFO_V4 = 4
_RUSAGE_INFO_V6 = 6
# NSProcessInfoThermalState: 0 nominal and 1 fair are not throttling
_THERMAL_STATES = {2: "serious", 3: "critical"}

# The uint64_t members of struct rusage_info_v6, without their ri_ prefix
_RUSAGE_FIELDS = """
user_time system_time pkg_idle_wkups interrupt_wkups pageins wired_size
resident_size phys_footprint proc_start_abstime proc_exit_abstime
child_user_time child_system_time child_pkg_idle_wkups
child_interrupt_wkups child_pageins child_elapsed_abstime
diskio_bytesread diskio_byteswritten cpu_time_qos_default
cpu_time_qos_maintenance cpu_time_qos_background cpu_time_qos_utility
cpu_time_qos_legacy cpu_time_qos_user_initiated
cpu_time_qos_user_interactive billed_system_time serviced_system_time
logical_writes lifetime_max_phys_footprint instructions cycles
billed_energy serviced_energy interval_max_phys_footprint runnable_time
flags user_ptime system_ptime pinstructions pcycles energy_nj penergy_nj
secure_time_in_system secure_ptime_in_system neural_footprint
lifetime_max_neural_footprint interval_max_neural_footprint
"""


class _RUsageInfo(ctypes.Structure):
    # struct rusage_info_v6; V4 is a prefix of it, ending before ri_flags
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in _RUSAGE_FIELDS.split()
    ] + [("reserved", ctypes.c_uint64 * 9)]


class _MachTimebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


def _thermal_state_reader():
    """Return a function reading [NSProcessInfo processInfo].thermalState."""
    ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
    for function in (objc.objc_getClass, objc.sel_registerName):
        function.argtypes = [ctypes.c_char_p]
        function.restype = ctypes.c_void_p
    address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    pointer = ctypes.c_void_p
    get_object = ctypes.CFUNCTYPE(pointer, pointer, pointer)(address)
    get_long = ctypes.CFUNCTYPE(ctypes.c_long, pointer, pointer)(address)
    info = get_object(objc.objc_getClass(b"NSProcessInfo"),
                      objc.sel_registerName(b"processInfo"))
    selector = objc.sel_registerName(b"thermalState")
    return lambda: get_long(info, selector)


class MacClock(Clock):
    """Child processes are not counted.  On Apple Silicon only the performance
    cores are used, so that a move to an efficiency core does not look like
    throttling.
    """

    def __init__(self):
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self._rusage = libc.proc_pid_rusage
        self._rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        timebase = _MachTimebase()
        libc.mach_timebase_info(ctypes.byref(timebase))
        # CPU times are in mach absolute time units
        self._tick = timebase.numer / timebase.denom / 1e9
        self._thermal_state = _thermal_state_reader()

        self._info = _RUsageInfo()
        self._flavor = _RUSAGE_INFO_V6
        if self._rusage(os.getpid(), self._flavor, ctypes.byref(self._info)):
            self._flavor = _RUSAGE_INFO_V4
        if not self._read()[0]:
            raise OSError("proc_pid_rusage does not count CPU cycles here")

    def _read(self):
        """(cycles, CPU seconds, P-core cycles, P-core seconds, thermal state)"""
        info = self._info
        if self._rusage(os.getpid(), self._flavor, ctypes.byref(info)):
            error = ctypes.get_errno()
            raise OSError(error, "proc_pid_rusage: %s" % os.strerror(error))
        return (info.cycles, (info.user_time + info.system_time) * self._tick,
                info.pcycles, (info.user_ptime + info.system_ptime) * self._tick,
                self._thermal_state())

    def _measure(self, before, after):
        cycles, seconds, pcycles, pseconds = (
            new - old for new, old in zip(after[:4], before[:4]))
        # A CPU with P-cores has counted some since the process started
        if after[2]:
            cycles, seconds = pcycles, pseconds
        state = _THERMAL_STATES.get(after[4])
        reason = "macOS thermal state: %s" % state if state else None
        return (_cycles_to_mhz(cycles, seconds), reason)


# --- Recording --------------------------------------------------------------

_CLOCKS = {"win32": WindowsClock, "linux": LinuxClock, "darwin": MacClock}
_clock = None


def open_clock(platform_name):
    if platform_name not in _CLOCKS:
        raise OSError("CPU clock readings are not supported on %s" % platform_name)
    return _CLOCKS[platform_name]()


def get_clock():
    """The Clock of this process, or False if there is none."""
    global _clock
    if _clock is None:
        try:
            _clock = open_clock(sys.platform)
        except (OSError, AttributeError):
            _clock = False
    return _clock


class ClockRecorder:
    """Context manager entered around each value of a run."""

    def __init__(self, clock=None):
        self._clock = get_clock() if clock is None else clock
        self._readings = []
        self._limit = None

    def __enter__(self):
        if self._clock:
            self._clock.start()

    def __exit__(self, *exc_info):
        if not self._clock:
            return
        mhz, limit = self._clock.stop()
        if mhz is not None:
            self._readings.append(mhz)
        if limit is not None:
            self._limit = limit

    def update_metadata(self, metadata):
        metadata.pop("cpu_clock_mhz", None)
        metadata.pop("cpu_limit", None)
        if self._readings:
            metadata["cpu_clock_mhz"] = round(statistics.median(self._readings))
        if self._limit is not None:
            metadata["cpu_limit"] = self._limit


def main():
    try:
        clock = open_clock(sys.platform)
    except (OSError, AttributeError) as exc:
        print("No clock readings: %s" % exc)
        sys.exit(1)

    for _ in range(5):
        clock.start()
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            pass
        mhz, limit = clock.stop()
        print("clock: %s MHz, OS limit: %s"
              % ("n/a" if mhz is None else round(mhz), limit or "none"))
