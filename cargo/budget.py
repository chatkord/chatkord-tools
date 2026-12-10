"""The memory every cargo run of a gate or a script builds within: the machine's memory less what the desktop keeps,
shared by the builds on the machine through a ledger of reservations, each run's within its own: on Linux a cgroup
scope (the kernel stops the build's own heaviest process when it goes over, never something outside it), on Windows a
job object with a memory limit.

Usage: budget.py run -- CMD...   (CMD under the budget; CHATKORD_BUDGET_GB sets it, in GB, instead of the rule)
                                 (the tree's scripts/gate/budget.toml `heaviest_gb`, or CHATKORD_HEAVIEST_GB: what its
                                 heaviest crate takes, so the jobs beside it fit)
                                 (CHATKORD_RUN_GB: the most a light script takes, its whole reservation; set by a
                                 script that builds no heavy crate, so it never waits for a heavy build's room)
       budget.py jobs            (GATE_BUILD_JOBS and GATE_CHECK_JOBS of a run alone on this machine)
       budget.py --self-test
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

GIB = 1024**3
# Memory left for the desktop is the larger of the floor and the share.
RESERVE_FLOOR = 4 * GIB
RESERVE_SHARE = 0.25
# What one test build's link peaks at.
BUILD_JOB_PEAK = 2 * GIB
# What one clippy rustc peaks at.
CHECK_JOB_PEAK = 1 * GIB
# A tree whose one crate takes far more than a job says so here, `heaviest_gb`, so the jobs beside it fit.
TREE_FILE = Path("scripts/gate/budget.toml")
# A run that ended within this share of the budget, non-zero, is taken to have been stopped by it.
STOPPED_SHARE = 0.98
# How often a run that does not fit yet looks at the ledger again.
POLL_SECONDS = 2


def budget(total, override_gb):
    """The bytes a build may use on a machine of `total` bytes: `override_gb` (a number of GB) when given, else the
    total less the reserve."""
    if override_gb is not None:
        try:
            chosen = int(float(override_gb) * GIB)
        except ValueError:
            raise ValueError(f"CHATKORD_BUDGET_GB is not a number: {override_gb!r}") from None
        if chosen <= 0 or chosen >= total:
            raise ValueError("CHATKORD_BUDGET_GB must be above 0 and below this machine's memory")
        return chosen
    left = total - max(RESERVE_FLOOR, int(total * RESERVE_SHARE))
    if left < GIB:
        raise ValueError("this machine leaves less than 1 GB to build in")
    return left


def jobs(limit, cores, peak, heaviest=0):
    """How many jobs fit in `limit`: one that may be the `heaviest` crate, and beside it as many of `peak` bytes as the
    rest holds, at most one per core."""
    return max(1, min(cores, 1 + max(0, limit - max(heaviest, peak)) // peak))


def heaviest(override_gb, start=None):
    """The bytes the tree's heaviest crate takes: `override_gb` (CHATKORD_HEAVIEST_GB) when given, else the
    `heaviest_gb` of the nearest TREE_FILE at or above `start`, else one build job's. `start` defaults to this file's
    folder, so an app that holds the protocol as a submodule finds its own wherever the build was started."""
    if override_gb is None:
        here = Path(start or Path(__file__).parent).resolve()
        for folder in (here, *here.parents):
            if (folder / TREE_FILE).is_file():
                override_gb = tomllib.loads((folder / TREE_FILE).read_text(encoding="utf-8")).get("heaviest_gb")
                break
    if override_gb is None:
        return BUILD_JOB_PEAK
    try:
        return int(float(override_gb) * GIB)
    except ValueError:
        raise ValueError(f"the heaviest crate's GB is not a number: {override_gb!r}") from None


def share_of(free, limit, heavy):
    """The bytes a run admitted beside `limit - free` reserved bytes sizes its jobs on, or None when it must wait:
    what is free, less room for one more run like it, so a second build never waits for a first that took it all."""
    floor = min(heavy + BUILD_JOB_PEAK, limit)
    if free < floor:
        return None
    return free - floor if free - floor >= floor else min(free, max(floor, limit - floor))


def reservation(share, cores, heavy):
    """The bytes a run whose jobs are sized on `share` reserves: the heaviest crate plus what those jobs hold beside
    it, never more than `share`."""
    need = max(heavy + (jobs(share, cores, peak, heavy) - 1) * peak for peak in (BUILD_JOB_PEAK, CHECK_JOB_PEAK))
    return min(need, share)


def start_time(pid):
    """What identifies the process `pid` for as long as it lives (its start time), or None when there is none, so a
    reused pid is not taken for its dead predecessor."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        process_query_limited_information = 0x1000
        handle = kernel.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        try:
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
                return None
            return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    try:
        return stat_start(Path(f"/proc/{pid}/stat").read_text(encoding="utf-8"))
    except OSError:
        return None


def stat_start(stat):
    """The start time in a `/proc/<pid>/stat` line, or None when it has none."""
    # The name in parentheses may hold spaces and parentheses; the start time is the 20th field after the last ")".
    fields = stat[stat.rfind(")") + 1:].split()
    return fields[19] if ")" in stat and len(fields) > 19 else None


def ledger_path():
    """The file that lists the memory every running build has reserved and the runs waiting, in order."""
    return lock_path().with_suffix(".ledger")


class LedgerError(Exception):
    """The ledger holds what no run wrote."""


def open_private(path, flags):
    """Opens `path` for this user alone, never through a link someone else placed."""
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


class Ledger:
    """The builds on this machine: `held`, the reservations {pid, start, command, bytes} of the running ones, and
    `waiting`, the runs {pid, start, command} in the order they asked. It is read and replaced whole, only under the
    lock of the machine's build lock file."""

    def __init__(self, path, lock_file, alive=lambda pid, start: start_time(pid) == start):
        self.path = path
        self.lock_file = lock_file
        self.alive = alive

    def update(self, change):
        """Reads the live entries under the lock, lets `change` return the state to keep and a result, writes the
        state back and returns the result."""
        with os.fdopen(open_private(self.lock_file, os.O_RDWR | os.O_CREAT), "r+b") as guard:
            lock(guard)
            try:
                state = self.read()
                for name in ("held", "waiting"):
                    state[name] = [entry for entry in state[name] if self.alive(entry["pid"], entry["start"])]
                state, result = change(state)
                # Written aside and renamed, so a run stopped mid-write leaves the whole old ledger or the new one.
                aside = self.path.with_name(f"{self.path.name}.{os.getpid()}")
                written = open_private(aside, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
                with os.fdopen(written, "w", encoding="utf-8") as out:
                    json.dump(state, out)
                os.replace(aside, self.path)
            finally:
                unlock(guard)
        return result

    def read(self):
        """The ledger's state, empty when there is no file; LedgerError when it holds anything else."""
        try:
            with os.fdopen(open_private(self.path, os.O_RDONLY), encoding="utf-8") as file:
                text = file.read()
        except FileNotFoundError:
            return {"held": [], "waiting": []}
        try:
            state = json.loads(text)
            fields = {"pid": int, "start": str, "command": str}
            if (
                isinstance(state, dict)
                and set(state) == {"held", "waiting"}
                and all(
                    isinstance(entries, list)
                    and all(
                        isinstance(entry, dict)
                        and set(entry) == set(fields) | ({"bytes"} if name == "held" else set())
                        and all(type(entry[key]) is kind for key, kind in fields.items())
                        and (name == "waiting" or type(entry["bytes"]) is int)
                        for entry in entries
                    )
                    for name, entries in state.items()
                )
            ):
                return state
        except json.JSONDecodeError:
            pass
        raise LedgerError(f"the build ledger {self.path} holds what no build wrote; delete it while no build runs")

    def admit(self, pid, start, command, limit, size, light=False):
        """Takes this run's place in the queue; when it is first, or `light`, and `size(free bytes)` gives the (bytes,
        share) it takes, reserves them and returns that pair, else returns the commands it waits for."""
        def change(state):
            held, waiting = state["held"], state["waiting"]
            ours = [index for index, entry in enumerate(waiting) if (entry["pid"], entry["start"]) == (pid, start)]
            if not ours:
                waiting.append({"pid": pid, "start": start, "command": command})
                ours = [len(waiting) - 1]
            sized = size(limit - sum(entry["bytes"] for entry in held)) if ours[0] == 0 or light else None
            if sized is None:
                return state, [entry["command"] for entry in held + waiting[: ours[0]]]
            waiting.pop(ours[0])
            held.append({"pid": pid, "start": start, "command": command, "bytes": sized[0]})
            return state, sized

        return self.update(change)

    def release(self, pid, start):
        """Takes this run out, whether it holds memory or waits for it."""
        def change(state):
            for name in ("held", "waiting"):
                state[name] = [entry for entry in state[name] if (entry["pid"], entry["start"]) != (pid, start)]
            return state, None

        self.update(change)


def lock(file):
    """Takes the exclusive lock on `file`, waiting for it."""
    if sys.platform == "win32":
        import msvcrt

        # A byte far past the start, where every version of this script locks.
        file.seek(1 << 20)
        while True:
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.05)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX)


def unlock(file):
    """Lets go of the lock `lock` took."""
    if sys.platform == "win32":
        import msvcrt

        file.seek(1 << 20)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def reserve(ledger, pid, start, command, limit, size, light=False, sleep=time.sleep):
    """Waits until this run is first in the queue and `size` admits it beside the other builds' reservations, takes
    them, and returns its (bytes, share); says once whom it waits for."""
    told = False
    while isinstance(admitted := ledger.admit(pid, start, command, limit, size, light), list):
        if not told:
            print(f"budget: waiting for memory held or asked for by: {'; '.join(admitted)}", file=sys.stderr,
                  flush=True)
            told = True
        sleep(POLL_SECONDS)
    return admitted


def sizer(limit, cores, heavy, cap=None):
    """The `size` of `Ledger.admit` for a run of this tree: its (bytes, share) given the free bytes, or None; a run
    with a `cap` (a light script's) sizes on at most that and its heaviest crate is one job's."""
    if cap is not None:
        limit, heavy = min(limit, cap), BUILD_JOB_PEAK

    def size(free):
        share = share_of(min(free, limit), limit, heavy)
        return None if share is None else (reservation(share, cores, heavy), share)

    return size


def run_cap(value, total):
    """The bytes CHATKORD_RUN_GB caps a light script's run at, or None when unset."""
    if value is None:
        return None
    try:
        chosen = int(float(value) * GIB)
    except ValueError:
        raise ValueError(f"CHATKORD_RUN_GB is not a number: {value!r}") from None
    if chosen < BUILD_JOB_PEAK or chosen > total:
        raise ValueError("CHATKORD_RUN_GB must be at least one build job's peak and within the budget")
    return chosen


def total_memory():
    """This machine's physical memory in bytes."""
    if sys.platform.startswith("linux"):
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
        raise SystemExit("FAIL: /proc/meminfo has no MemTotal")
    if sys.platform == "win32":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_uint32),
                ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise SystemExit("FAIL: Windows did not say how much memory this machine has")
        return status.ullTotalPhys
    raise SystemExit("FAIL: the build budget knows Linux and Windows only")


def lock_path():
    """The file whose lock is held while a build reads or changes the ledger."""
    if sys.platform == "win32":
        folder = Path(os.environ["LOCALAPPDATA"]) / "chatkord"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "build.lock"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "chatkord-build.lock"
    return Path(f"/tmp/chatkord-build-{os.getuid()}.lock")


def stopped_sentence(limit):
    """The one line a person reads when the budget stopped the build."""
    return (
        f"FAIL: the build passed its {limit / GIB:.1f} GB memory budget and was stopped; "
        "close something, or set CHATKORD_BUDGET_GB or fewer jobs"
    )


def set_jobs(limit, cores, heavy):
    """Sets the job counts the person did not set from `limit`, and names them in CHATKORD_BUDGET_JOBS."""
    chosen = []
    for name, peak in (("CARGO_BUILD_JOBS", BUILD_JOB_PEAK), ("GATE_BUILD_JOBS", BUILD_JOB_PEAK),
                       ("GATE_CHECK_JOBS", CHECK_JOB_PEAK)):
        if not os.environ.get(name):
            os.environ[name] = str(jobs(limit, cores, peak, heavy))
            chosen.append(name)
    # Another machine, such as Podman's on Windows, sizes the jobs it was not given by a person.
    os.environ["CHATKORD_BUDGET_JOBS"] = " ".join(chosen)


# Cargo commands that start no compiler: they need no reservation, so they never queue behind a build.
NO_COMPILE = frozenset({"metadata", "tree", "fetch", "fmt", "locate-project", "pkgid", "deny", "search", "version"})


def compiles(cmd):
    """Whether `cmd` may start a compiler: anything but a cargo command in NO_COMPILE."""
    words = [word for word in cmd[1:] if not word.startswith(("-", "+"))]
    return not (Path(cmd[0]).stem == "cargo" and words and words[0] in NO_COMPILE)


def run_direct(cmd):
    """Runs `cmd` as it is and exits with its code."""
    if sys.platform == "win32":
        sys.exit(subprocess.run(cmd, check=False).returncode)
    os.execvp(cmd[0], cmd)


def run(cmd):
    """Runs `cmd` under the budget, and exits with its code."""
    if sys.platform == "win32":
        # Windows looks in System32 before PATH, where `bash` is WSL's, not Git Bash's.
        cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    if os.environ.get("CHATKORD_BUDGET") or not compiles(cmd):
        run_direct(cmd)
    cores = os.cpu_count() or 1
    try:
        heavy = heaviest(os.environ.get("CHATKORD_HEAVIEST_GB"))
    except ValueError as error:
        raise SystemExit(f"FAIL: {error}") from None
    if os.environ.get("CI") or os.environ.get("CHATKORD_IN_BUILDER"):
        os.environ["CHATKORD_BUDGET"] = "unbounded"
        set_jobs(total_memory(), cores, heavy)
        run_direct(cmd)
    try:
        total = budget(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))
        cap = run_cap(os.environ.get("CHATKORD_RUN_GB"), total)
        if cap is not None:
            heavy = BUILD_JOB_PEAK
    except ValueError as error:
        raise SystemExit(f"FAIL: {error}") from None
    pid = os.getpid()
    start = start_time(pid)
    if start is None:
        raise SystemExit("FAIL: this run cannot tell its own start time, which its reservation is known by")
    if sys.platform != "win32":
        # A wrapper stopped by a signal still stops its build and gives its memory back.
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, lambda number, frame: sys.exit(128 + number))
    ledger = Ledger(ledger_path(), lock_path())
    unit = f"chatkord-build-{pid}-{start}"
    child = None
    try:
        need, share = reserve(ledger, pid, start, " ".join(sys.argv[1:]), total, sizer(total, cores, heavy, cap),
                              light=cap is not None)
        os.environ["CHATKORD_BUDGET"] = str(need)
        set_jobs(share, cores, heavy)
        if sys.platform == "win32":
            code = run_in_job(cmd, need)
        else:
            if shutil.which("systemd-run") is None:
                raise SystemExit("FAIL: systemd-run is required for the build's memory budget")
            child = subprocess.Popen(
                ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
                 "-p", f"MemoryMax={need}", "-p", "MemorySwapMax=0", "-p", "MemoryZSwapMax=0",
                 # Only the process the kernel picks is stopped, so this guard lives to say why.
                 "-p", "OOMPolicy=continue", "--",
                 sys.executable, "-I", os.path.abspath(__file__), "inside", "--", *cmd],
            )
            code = child.wait()
    except LedgerError as error:
        raise SystemExit(f"FAIL: {error}") from None
    finally:
        if child is not None and child.poll() is None:
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # The scope may not exist yet.
            child.terminate()
            child.wait()
        ledger.release(pid, start)
    sys.exit(code)


def inside(cmd):
    """Runs `cmd` inside the scope, and says so when the kernel stopped something in it for memory."""
    code = subprocess.run(cmd, check=False).returncode
    # A process ended by a signal exits as a shell reports it, 128 and the signal.
    code = 128 - code if code < 0 else code
    limit = int(os.environ.get("CHATKORD_BUDGET", "0"))
    try:
        line = next(
            entry for entry in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
            if entry.startswith("0::")
        )
        events = (Path("/sys/fs/cgroup") / line[3:].lstrip("/") / "memory.events").read_text(encoding="utf-8")
        killed = dict(entry.split() for entry in events.splitlines()).get("oom_kill", "0")
    except (OSError, StopIteration, ValueError):
        killed = "0"
    if int(killed) > 0:
        print(stopped_sentence(limit), file=sys.stderr)
    sys.exit(code)


def run_in_job(cmd, limit):
    """Runs `cmd` in a Windows job object whose memory is `limit`, and returns its code."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    extended_limit_information = 9
    limit_job_memory = 0x200
    kill_on_job_close = 0x2000
    kernel = ctypes.WinDLL("kernel32")
    # Without these ctypes passes a handle as a 32-bit int, which the current process's pseudo-handle overflows.
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    for name, extra in (("SetInformationJobObject", []), ("QueryInformationJobObject", [wintypes.LPDWORD])):
        call = getattr(kernel, name)
        call.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, *extra]
        call.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise SystemExit("FAIL: Windows did not make the build's job object")
    info = ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = limit_job_memory | kill_on_job_close
    info.JobMemoryLimit = limit
    if not kernel.SetInformationJobObject(job, extended_limit_information, ctypes.byref(info), ctypes.sizeof(info)):
        raise SystemExit("FAIL: Windows did not set the build's memory limit")
    # Every child is born inside it; cargo's own job nests in this one.
    if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise SystemExit("FAIL: Windows did not put the build in its job object")
    code = subprocess.run(cmd, check=False).returncode
    seen = ExtendedLimits()
    if (
        code != 0
        and kernel.QueryInformationJobObject(
            job, extended_limit_information, ctypes.byref(seen), ctypes.sizeof(seen), None
        )
        and seen.PeakJobMemoryUsed >= limit * STOPPED_SHARE
    ):
        print(stopped_sentence(limit), file=sys.stderr)
    return code


def self_test():
    """Checks the budget and the job counts against a table; returns the wrong cases."""
    wrong = []
    for total, override, expected in (
        (int(13.4 * GIB), None, int(13.4 * GIB) - 4 * GIB),
        (80 * GIB, None, 60 * GIB),
        (16 * GIB, None, 12 * GIB),
        (4 * GIB, None, ValueError),
        (16 * GIB, "6", 6 * GIB),
        (16 * GIB, "6.5", int(6.5 * GIB)),
        (16 * GIB, "0", ValueError),
        (16 * GIB, "16", ValueError),
        (16 * GIB, "many", ValueError),
    ):
        try:
            got = budget(total, override)
        except ValueError:
            got = ValueError
        if got != expected:
            wrong.append(f"budget({total}, {override!r}) = {got}, expected {expected}")
    for limit, cores, peak, heavy, expected in (
        (12 * GIB, 16, 2 * GIB, 0, 6),
        (60 * GIB, 8, 2 * GIB, 0, 8),
        (GIB, 8, 2 * GIB, 0, 1),
        (12 * GIB, 16, GIB, 0, 12),
        (12 * GIB, 1, GIB, 0, 1),
        (int(9.4 * GIB), 16, 2 * GIB, 7 * GIB, 2),
        (int(9.4 * GIB), 16, GIB, 7 * GIB, 3),
        (6 * GIB, 16, 2 * GIB, 7 * GIB, 1),
        (60 * GIB, 32, 2 * GIB, 7 * GIB, 27),
    ):
        got = jobs(limit, cores, peak, heavy)
        if got != expected:
            wrong.append(f"jobs({limit}, {cores}, {peak}, {heavy}) = {got}, expected {expected}")
    for free, limit, heavy, expected in (
        (24 * GIB, 24 * GIB, 2 * GIB, 20 * GIB),
        (24 * GIB, 24 * GIB, 13 * GIB, 15 * GIB),
        (int(16.7 * GIB), 23 * GIB, 9 * GIB, 12 * GIB),
        (10 * GIB, 24 * GIB, 2 * GIB, 6 * GIB),
        (6 * GIB, 24 * GIB, 2 * GIB, 6 * GIB),
        (3 * GIB, 24 * GIB, 2 * GIB, None),
        (8 * GIB, 8 * GIB, 9 * GIB, 8 * GIB),
    ):
        got = share_of(free, limit, heavy)
        if got != expected:
            wrong.append(f"share_of({free}, {limit}, {heavy}) = {got}, expected {expected}")
    for share, cores, heavy, expected in (
        (12 * GIB, 12, 9 * GIB, 12 * GIB),
        (24 * GIB, 12, 9 * GIB, (9 + 2 * 7) * GIB),
        (60 * GIB, 12, 9 * GIB, (9 + 2 * 11) * GIB),
        (60 * GIB, 4, 9 * GIB, (9 + 2 * 3) * GIB),
        (8 * GIB, 12, 9 * GIB, 8 * GIB),
    ):
        got = reservation(share, cores, heavy)
        if got != expected:
            wrong.append(f"reservation({share}, {cores}, {heavy}) = {got}, expected {expected}")
    # Two runs of the 12-core, 23.5 GB machine fit side by side, and the second is not starved of jobs.
    limit, heavy = int(23.5 * GIB), 2 * GIB
    size = sizer(limit, 12, heavy)
    first = size(limit)
    second = size(limit - first[0])
    if second is None or first[0] + second[0] > limit or jobs(second[1], 12, BUILD_JOB_PEAK, heavy) < 2:
        wrong.append(f"two runs of {limit} bytes: {first}, then {second}")
    # A light script's run fits beside a heavy one that took most of the budget, and holds no more than its cap.
    light = sizer(limit, 12, 9 * GIB, 4 * GIB)(limit - 19 * GIB)
    if light is None or light[0] > 4 * GIB:
        wrong.append(f"a 4 GB light run beside 19 GB held: {light}")
    for value, expected in ((None, None), ("4", 4 * GIB)):
        if run_cap(value, limit) != expected:
            wrong.append(f"run_cap({value!r}) = {run_cap(value, limit)}, expected {expected}")
    for value in ("1", "x", "40"):
        try:
            run_cap(value, limit)
            wrong.append(f"run_cap({value!r}) accepted")
        except ValueError:
            pass
    for cmd, expected in (
        (["cargo", "metadata", "--offline"], False),
        (["/usr/bin/cargo", "+nightly", "fmt"], False),
        (["cargo", "--locked", "tree"], False),
        (["cargo", "build", "-p", "ui"], True),
        (["cargo", "nextest", "run"], True),
        (["bash", "metadata"], True),
        (["cargo"], True),
    ):
        if compiles(cmd) != expected:
            wrong.append(f"compiles({cmd}) = {compiles(cmd)}, expected {expected}")
    wrong.extend(self_test_ledger())
    return wrong


def self_test_ledger():
    """Checks the ledger with made-up processes: what fits is admitted in order, the rest waits, the dead are
    reaped, and a ledger no run wrote is refused."""
    wrong = []
    own = os.getpid()
    mine = start_time(own)
    if mine is None:
        return ["start_time(own pid) = None"]
    for stat, expected in (
        (f"7 (a) b (c) d) S {' '.join(str(n) for n in range(4, 23))} 99", "22"),
        ("7 (cut", None),
        ("no name", None),
    ):
        if stat_start(stat) != expected:
            wrong.append(f"stat_start({stat!r}) = {stat_start(stat)}, expected {expected}")
    ten = lambda free: (10 * GIB, 10 * GIB) if free >= 10 * GIB else None
    with tempfile.TemporaryDirectory() as folder:
        living = {(1, "a"), (2, "b"), (3, "c"), (4, "d")}
        ledger = Ledger(Path(folder) / "t.ledger", Path(folder) / "t.lock",
                        alive=lambda pid, start: (pid, start) in living)
        admit = lambda pid, start, name: ledger.admit(pid, start, name, 24 * GIB, ten)
        steps = (
            ("first fits", lambda: admit(1, "a", "one"), (10 * GIB, 10 * GIB)),
            ("second fits beside it", lambda: admit(2, "b", "two"), (10 * GIB, 10 * GIB)),
            ("third waits", lambda: admit(3, "c", "three"), ["one", "two"]),
            ("fourth waits behind it", lambda: admit(4, "d", "four"), ["one", "two", "three"]),
        )
        for name, step, expected in steps:
            if step() != expected:
                wrong.append(f"ledger: {name}")
        # A light run (a capped script's, short) goes past heavier runs waiting when it fits beside those that hold.
        if ledger.admit(5, "e", "light", 24 * GIB, lambda free: (2 * GIB, 2 * GIB), light=True) != (2 * GIB, 2 * GIB):
            wrong.append("ledger: a light run that fits waited behind heavier ones")
        ledger.release(5, "e")
        living.discard((1, "a"))
        if admit(4, "d", "four") != ["two", "three"]:
            wrong.append("ledger: a later run went before an earlier one")
        if admit(3, "c", "three") != (10 * GIB, 10 * GIB):
            wrong.append("ledger: a dead pid was not reaped")
        living.discard((2, "b"))
        living.add((2, "other"))
        state = lambda: ledger.update(lambda state: (state, state))
        if [entry["pid"] for entry in state()["held"]] != [3]:
            wrong.append("ledger: a reused pid was not reaped")
        ledger.release(3, "c")
        ledger.release(4, "d")
        if state() != {"held": [], "waiting": []}:
            wrong.append("ledger: release left an entry")
        for text in ("", "[]", '{"held": [], "waiting": [{"pid": 1}]}', "{"):
            ledger.path.write_text(text, encoding="utf-8")
            try:
                state()
                wrong.append(f"ledger: {text!r} was taken for a ledger")
            except LedgerError:
                pass
        if start_time(own) != mine or Ledger(Path(folder) / "u.ledger", Path(folder) / "u.lock").alive(own, mine + "0"):
            wrong.append("ledger: start_time does not tell a process from its pid's reuse")
    return wrong


def main(args):
    match args:
        case ["--self-test"]:
            wrong = self_test()
            if wrong:
                print("\n".join(wrong))
                return 1
            print("budget self-test: every case answered")
            return 0
        case ["run", "--", *cmd] if cmd:
            run(cmd)
        case ["inside", "--", *cmd] if cmd:
            inside(cmd)
        case ["jobs"]:
            try:
                limit = budget(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))
                heavy = heaviest(os.environ.get("CHATKORD_HEAVIEST_GB"))
            except ValueError as error:
                raise SystemExit(f"FAIL: {error}") from None
            cores = os.cpu_count() or 1
            share = share_of(limit, limit, heavy)
            print(jobs(share, cores, BUILD_JOB_PEAK, heavy), jobs(share, cores, CHECK_JOB_PEAK, heavy))
            return 0
        case _:
            print(__doc__.split("Usage:")[1].split('"""')[0].strip())
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
