"""The memory every cargo run of a gate or a script builds within: the machine's memory less what the desktop keeps,
one build at a time on the machine, and on Linux a cgroup scope (the kernel stops the build's own heaviest process
when it goes over, never something outside it), on Windows a job object with a memory limit.

Usage: budget.py run -- CMD...   (CMD under the budget; CHATKORD_BUDGET_GB sets it, in GB, instead of the rule)
                                 (the tree's scripts/gate/budget.toml `heaviest_gb`, or CHATKORD_HEAVIEST_GB: what its
                                 heaviest crate takes, so the jobs beside it fit)
       budget.py jobs            (GATE_BUILD_JOBS and GATE_CHECK_JOBS for this machine's budget)
       budget.py --self-test
"""
import os
import shutil
import subprocess
import sys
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
    """The file whose lock is held by the one build running on this machine."""
    if sys.platform == "win32":
        folder = Path(os.environ["LOCALAPPDATA"]) / "chatkord"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "build.lock"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "chatkord-build.lock"
    return Path(f"/tmp/chatkord-build-{os.getuid()}.lock")


def take_lock():
    """Waits for the machine's build lock, then holds it and returns the open file: keep it open as long as the build
    runs."""
    command = " ".join(sys.argv[1:])
    file = os.fdopen(os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8")
    if sys.platform == "win32":
        import msvcrt

        # A byte far past the text, so the holder's command line stays readable by whoever waits.
        def attempt(mode):
            file.seek(1 << 20)
            msvcrt.locking(file.fileno(), mode, 1)

        try:
            attempt(msvcrt.LK_NBLCK)
        except OSError:
            say_waiting(file)
            while True:
                try:
                    attempt(msvcrt.LK_NBLCK)
                    break
                except OSError:
                    time.sleep(1)
    else:
        import fcntl

        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say_waiting(file)
            fcntl.flock(file, fcntl.LOCK_EX)
    file.seek(0)
    file.truncate()
    file.write(command)
    file.flush()
    return file


def say_waiting(file):
    """Tells once whose build this one waits for."""
    file.seek(0)
    print(f"budget: waiting for another build to finish: {file.read().strip()}", file=sys.stderr, flush=True)


def stopped_sentence(limit):
    """The one line a person reads when the budget stopped the build."""
    return (
        f"FAIL: the build passed its {limit / GIB:.1f} GB memory budget and was stopped; "
        "close something, or set CHATKORD_BUDGET_GB or fewer jobs"
    )


def set_jobs(limit, cores):
    """Sets the job counts the person did not set, and names them in CHATKORD_BUDGET_JOBS."""
    try:
        heavy = heaviest(os.environ.get("CHATKORD_HEAVIEST_GB"))
    except ValueError as error:
        raise SystemExit(f"FAIL: {error}") from None
    chosen = []
    for name, peak in (("CARGO_BUILD_JOBS", BUILD_JOB_PEAK), ("GATE_BUILD_JOBS", BUILD_JOB_PEAK),
                       ("GATE_CHECK_JOBS", CHECK_JOB_PEAK)):
        if not os.environ.get(name):
            os.environ[name] = str(jobs(limit, cores, peak, heavy))
            chosen.append(name)
    # Another machine, such as Podman's on Windows, sizes the jobs it was not given by a person.
    os.environ["CHATKORD_BUDGET_JOBS"] = " ".join(chosen)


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
    if os.environ.get("CHATKORD_BUDGET"):
        run_direct(cmd)
    cores = os.cpu_count() or 1
    if os.environ.get("CI") or os.environ.get("CHATKORD_IN_BUILDER"):
        os.environ["CHATKORD_BUDGET"] = "unbounded"
        set_jobs(total_memory(), cores)
        run_direct(cmd)
    try:
        limit = budget(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))
    except ValueError as error:
        raise SystemExit(f"FAIL: {error}") from None
    lock = take_lock()
    os.environ["CHATKORD_BUDGET"] = str(limit)
    set_jobs(limit, cores)
    if sys.platform == "win32":
        code = run_in_job(cmd, limit)
    else:
        if shutil.which("systemd-run") is None:
            raise SystemExit("FAIL: systemd-run is required for the build's memory budget")
        code = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", f"MemoryMax={limit}",
             "-p", "MemorySwapMax=0", "-p", "MemoryZSwapMax=0",
             # Only the process the kernel picks is stopped, so this guard lives to say why.
             "-p", "OOMPolicy=continue", "--",
             sys.executable, "-I", os.path.abspath(__file__), "inside", "--", *cmd],
            check=False,
        ).returncode
    lock.close()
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
            print(jobs(limit, cores, BUILD_JOB_PEAK, heavy), jobs(limit, cores, CHECK_JOB_PEAK, heavy))
            return 0
        case _:
            print(__doc__.split("Usage:")[1].split('"""')[0].strip())
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
