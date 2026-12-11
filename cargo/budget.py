"""The memory every cargo run of a gate or a script builds within: the machine's memory less what the desktop keeps,
shared by the builds on the machine through a ledger of reservations, each run's within its own: on Linux a cgroup
scope (the kernel stops the build's own heaviest process when it goes over, never something outside it), on Windows a
job object with a memory limit.

Usage: budget.py run -- CMD...   (CMD under the budget; CHATKORD_BUDGET_GB sets it, in GB, instead of the rule)
                                 (the tree's scripts/gate/budget.toml `heaviest_gb`, or CHATKORD_HEAVIEST_GB: what its
                                 heaviest crate takes, so the jobs beside it fit)
                                 (CHATKORD_RUN_GB: the most a light script takes, its whole reservation; set by a
                                 script that builds no heavy crate, so it never waits for a heavy build's room)
                                 (its `heaviest_crate`, rustc's name for that crate: on Linux a run reserves without
                                 it and each rustc of it waits for a raise by its GB, given back when it exits)
       budget.py heavy -- CMD    (rustc.sh's: runs CMD, a rustc of the heaviest crate, within its run's raise)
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
# The ledger's shape; one with only `held` and `waiting` is the earlier one, whose runs reserved their heaviest crate.
LEDGER_VERSION = 2
# Cargo's RUSTC_WRAPPER for a tree that names its heaviest crate.
RUSTC_WRAPPER = Path(__file__).with_name("rustc.sh")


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


def tree_settings(start=None):
    """The nearest TREE_FILE at or above `start`, read, or {} when there is none. `start` defaults to this file's
    folder, so an app that holds chatkord-tools as a submodule finds its own wherever the build was started."""
    here = Path(start or Path(__file__).parent).resolve()
    for folder in (here, *here.parents):
        if (folder / TREE_FILE).is_file():
            return tomllib.loads((folder / TREE_FILE).read_text(encoding="utf-8"))
    return {}


def heaviest(override_gb, start=None):
    """The bytes the tree's heaviest crate takes: `override_gb` (CHATKORD_HEAVIEST_GB) when given, else the
    `heaviest_gb` of the tree's TREE_FILE, else one build job's."""
    if override_gb is None:
        override_gb = tree_settings(start).get("heaviest_gb")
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


def empty():
    """A ledger with no run in it."""
    return {"version": LEDGER_VERSION, "held": [], "waiting": [], "raises": []}


# Each list's entries' fields; a held run's `raise` is the most it may ask on top of `bytes` for its heaviest crate.
ENTRY_FIELDS = {
    "held": {"pid": int, "start": str, "command": str, "bytes": int, "raise": int},
    "waiting": {"pid": int, "start": str, "command": str},
    "raises": {"pid": int, "start": str, "command": str, "bytes": int},
}


def entries_valid(state, lists):
    """Whether `state` is a dict of exactly `lists`, each a list of entries with exactly their typed fields."""
    return isinstance(state, dict) and all(
        isinstance(state.get(name), list)
        and all(
            isinstance(entry, dict)
            and set(entry) == set(fields)
            and all(type(entry[key]) is kind for key, kind in fields.items())
            for entry in state[name]
        )
        for name, fields in lists.items()
    )


class Ledger:
    """The builds on this machine: `held`, the reservations {pid, start, command, bytes, raise} of the running ones,
    `waiting`, the runs {pid, start, command} in the order they asked, and `raises`, the heaviest crates' rustcs
    {pid, start, command, bytes} in the order they asked, the first holding its bytes. It is read and replaced whole,
    only under the lock of the machine's build lock file."""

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
                for name in ("held", "waiting", "raises"):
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
        """The ledger's state, empty when there is no file; LedgerError when it holds anything else. An earlier
        ledger's runs reserved their heaviest crate whole, so each is read as holding no raise."""
        try:
            with os.fdopen(open_private(self.path, os.O_RDONLY), encoding="utf-8") as file:
                text = file.read()
        except FileNotFoundError:
            return empty()
        try:
            state = json.loads(text)
            if entries_valid(state, ENTRY_FIELDS) and set(state) == set(empty()) and state["version"] == LEDGER_VERSION:
                return state
            earlier = {"held": {**ENTRY_FIELDS["held"]}, "waiting": ENTRY_FIELDS["waiting"]}
            del earlier["held"]["raise"]
            if entries_valid(state, earlier) and set(state) == set(earlier):
                held = [{**entry, "raise": 0} for entry in state["held"]]
                return {"version": LEDGER_VERSION, "held": held, "waiting": state["waiting"], "raises": []}
        except json.JSONDecodeError:
            pass
        raise LedgerError(f"the build ledger {self.path} holds what no build wrote; delete it while no build runs")

    def admit(self, pid, start, command, limit, size, light=False, raise_bytes=0):
        """Takes this run's place in the queue; when it is first, or `light`, and `size(free bytes)` gives the (bytes,
        share) it takes, reserves them, with `raise_bytes` it may ask later, and returns that pair, else returns the
        commands it waits for."""
        def change(state):
            held, waiting = state["held"], state["waiting"]
            ours = [index for index, entry in enumerate(waiting) if (entry["pid"], entry["start"]) == (pid, start)]
            if not ours:
                waiting.append({"pid": pid, "start": start, "command": command})
                ours = [len(waiting) - 1]
            # Admission leaves room for the largest raise any run may ask and only the first raise holds, so the
            # first always fits; it ends with its rustc and the next takes that room: no raise waits forever.
            asked = [entry["bytes"] for entry in state["raises"]]
            room = max([raise_bytes, *(entry["raise"] for entry in held), *asked])
            free = limit - sum(entry["bytes"] for entry in held) - room
            sized = size(free) if ours[0] == 0 or light else None
            if sized is None:
                return state, [entry["command"] for entry in held + waiting[: ours[0]]]
            waiting.pop(ours[0])
            held.append({"pid": pid, "start": start, "command": command, "bytes": sized[0], "raise": raise_bytes})
            return state, sized

        return self.update(change)

    def ask_raise(self, pid, start, command, size, limit):
        """Takes this rustc's place among the raises; returns True when it is first and its `size` fits beside what is
        held, which then holds it, else the commands it waits for."""
        def change(state):
            raises = state["raises"]
            ours = [index for index, entry in enumerate(raises) if (entry["pid"], entry["start"]) == (pid, start)]
            if not ours:
                raises.append({"pid": pid, "start": start, "command": command, "bytes": size})
                ours = [len(raises) - 1]
            if ours[0] == 0 and sum(entry["bytes"] for entry in state["held"]) + size <= limit:
                return state, True
            return state, [entry["command"] for entry in raises[: ours[0]]] or ["the runs that hold the budget"]

        return self.update(change)

    def release(self, pid, start):
        """Takes this run or rustc out, whether it holds memory or waits for it."""
        def change(state):
            for name in ("held", "waiting", "raises"):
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


def wait_for(ask, sleep=time.sleep):
    """Calls `ask` until it returns anything but a list of the commands it waits for, and returns that; says once
    whom it waits for."""
    told = False
    while isinstance(answer := ask(), list):
        if not told:
            print(f"budget: waiting for memory held or asked for by: {'; '.join(answer)}", file=sys.stderr,
                  flush=True)
            told = True
        sleep(POLL_SECONDS)
    return answer


def reserve(ledger, pid, start, command, limit, size, light=False, raise_bytes=0, sleep=time.sleep):
    """Waits until this run is first in the queue and `size` admits it beside the other builds' reservations, takes
    them, and returns its (bytes, share)."""
    return wait_for(lambda: ledger.admit(pid, start, command, limit, size, light, raise_bytes), sleep)


def heavy_plan(platform, crate, heavy, cap):
    """The (bytes a run sizes its heaviest crate at, bytes each rustc of `crate` raises it by): a Linux run of a tree
    that names its heaviest crate reserves one job's peak for it and raises the rest while that rustc runs; any other
    run reserves it whole and never raises."""
    if platform != "linux" or not crate or cap is not None or heavy <= BUILD_JOB_PEAK:
        return heavy, 0
    return BUILD_JOB_PEAK, heavy - BUILD_JOB_PEAK


def wrapper_env(crate, unit, raise_bytes, environ):
    """The variables that put a run's rustcs behind RUSTC_WRAPPER, keeping a wrapper the person set; none when the run
    never raises."""
    if not raise_bytes:
        return {}
    chosen = {"RUSTC_WRAPPER": str(RUSTC_WRAPPER), "CHATKORD_HEAVIEST_CRATE": crate, "CHATKORD_BUDGET_UNIT": unit,
              "CHATKORD_BUDGET_RAISE": str(raise_bytes), "CHATKORD_BUDGET_PYTHON": sys.executable}
    if environ.get("RUSTC_WRAPPER"):
        chosen["CHATKORD_RUSTC_WRAPPER"] = environ["RUSTC_WRAPPER"]
    return chosen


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
    crate = tree_settings().get("heaviest_crate")
    heavy, raise_bytes = heavy_plan(sys.platform, crate, heavy, cap)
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
                              light=cap is not None, raise_bytes=raise_bytes)
        os.environ["CHATKORD_BUDGET"] = str(need)
        os.environ.update(wrapper_env(crate, unit, raise_bytes, os.environ))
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


def set_cap(unit, limit):
    """Sets the run's scope's memory cap to `limit` bytes; says whether it did."""
    return subprocess.run(
        ["systemctl", "--user", "set-property", "--runtime", f"{unit}.scope", f"MemoryMax={limit}"],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def die_with(parent):
    """The forked rustc's first step: the kernel kills it when `parent`, the wrapper, dies, so a wrapper killed
    outright, whose raise the ledger then drops, leaves no rustc using that raise."""
    import ctypes

    def arm():
        pr_set_pdeathsig = 1
        ctypes.CDLL(None, use_errno=True).prctl(pr_set_pdeathsig, signal.SIGKILL)
        # The wrapper may have died before the request was made.
        if os.getppid() != parent:
            os._exit(137)

    return arm


def run_heavy(cmd):
    """Runs `cmd`, a rustc of the heaviest crate, once its run's raise is held: the ledger first, then the scope's
    cap; both go back when it ends, the cap first, so the cap never stands above what the ledger holds."""
    base = int(os.environ["CHATKORD_BUDGET"])
    size = int(os.environ["CHATKORD_BUDGET_RAISE"])
    unit = os.environ["CHATKORD_BUDGET_UNIT"]
    pid = os.getpid()
    start = start_time(pid)
    if start is None:
        raise SystemExit("FAIL: this rustc cannot tell its own start time, which its raise is known by")
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda number, frame: sys.exit(128 + number))
    ledger = Ledger(ledger_path(), lock_path())
    total = budget(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))
    raised = False
    try:
        wait_for(lambda: ledger.ask_raise(pid, start, f"rustc {os.environ['CHATKORD_HEAVIEST_CRATE']}", size, total))
        raised = set_cap(unit, base + size)
        if not raised:
            raise SystemExit("FAIL: the build's memory cap could not be raised for its heaviest crate")
        # Open descriptors kept: cargo's jobserver is a pipe rustc inherits, without which it sizes its own threads.
        code = subprocess.run(cmd, check=False, close_fds=False, preexec_fn=die_with(pid)).returncode
    except LedgerError as error:
        raise SystemExit(f"FAIL: {error}") from None
    finally:
        lowered = not raised or set_cap(unit, base)
        if not lowered:
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], check=False)
        ledger.release(pid, start)
        if not lowered:
            raise SystemExit("FAIL: the build's memory cap could not be lowered again, so the build was stopped")
    sys.exit(128 - code if code < 0 else code)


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
    wrong.extend(self_test_raise())
    return wrong


def self_test_raise():
    """Checks the heaviest crate's raise: who raises, the wrapper's variables and words, and two runs' rustcs both
    asking, the second given the room once the first ends while the ledger never holds past the budget."""
    wrong = []
    for platform, crate, cap, expected in (
        ("linux", "ui_slint", None, (2 * GIB, 7 * GIB)),
        ("win32", "ui_slint", None, (9 * GIB, 0)),
        ("linux", None, None, (9 * GIB, 0)),
        ("linux", "ui_slint", 4 * GIB, (9 * GIB, 0)),
    ):
        if heavy_plan(platform, crate, 9 * GIB, cap) != expected:
            wrong.append(f"heavy_plan({platform}, {crate}, {cap}) = {heavy_plan(platform, crate, 9 * GIB, cap)}")
    if wrapper_env("ui_slint", "u", 0, {}) != {}:
        wrong.append("a run that never raises was given a wrapper")
    chained = wrapper_env("ui_slint", "u", 7 * GIB, {"RUSTC_WRAPPER": "sccache"})
    if chained.get("CHATKORD_RUSTC_WRAPPER") != "sccache" or chained.get("RUSTC_WRAPPER") != str(RUSTC_WRAPPER):
        wrong.append(f"the wrapper does not keep the person's: {chained}")
    if sys.platform != "win32":
        for extra, args, expected in (
            ({}, ["echo", "--crate-name", "other"], "--crate-name other"),
            ({"CHATKORD_RUSTC_WRAPPER": "echo"}, ["rustc", "--crate-name", "other"], "rustc --crate-name other"),
            ({}, ["rustc", "--crate-name", "ui_slint"],
             f"-I {RUSTC_WRAPPER.parent}/budget.py heavy -- rustc --crate-name ui_slint"),
        ):
            env = {"PATH": os.environ.get("PATH", ""), "CHATKORD_HEAVIEST_CRATE": "ui_slint",
                   "CHATKORD_BUDGET_PYTHON": "echo", **extra}
            got = subprocess.run(["bash", str(RUSTC_WRAPPER), *args], env=env, capture_output=True, text=True,
                                 check=False).stdout.strip()
            if got != expected:
                wrong.append(f"rustc.sh {args} ran {got!r}, expected {expected!r}")
    limit = 24 * GIB
    eight = lambda free: (8 * GIB, 8 * GIB) if free >= 4 * GIB else None
    with tempfile.TemporaryDirectory() as folder:
        living = {(1, "a"), (2, "b"), (3, "c"), (11, "x"), (12, "y"), (13, "z")}
        ledger = Ledger(Path(folder) / "r.ledger", Path(folder) / "r.lock",
                        alive=lambda pid, start: (pid, start) in living)
        state = lambda: ledger.update(lambda state: (state, state))
        within = lambda: sum(entry["bytes"] for entry in state()["held"] + state()["raises"][:1]) <= limit
        admit = lambda pid, start, name, **extra: ledger.admit(pid, start, name, limit, eight, **extra)
        ask = lambda pid, start, name: ledger.ask_raise(pid, start, name, 7 * GIB, limit)
        steps = (
            ("a run is admitted beside room for its raise", lambda: admit(1, "a", "A", raise_bytes=7 * GIB),
             (8 * GIB, 8 * GIB)),
            ("a second fits beside it and that room", lambda: admit(2, "b", "B", raise_bytes=7 * GIB),
             (8 * GIB, 8 * GIB)),
            ("a third would take the raise's room", lambda: admit(3, "c", "C", light=True), ["A", "B"]),
            ("the first run's rustc is raised", lambda: ask(11, "x", "A's"), True),
            ("the second run's rustc waits", lambda: ask(12, "y", "B's"), ["A's"]),
            ("the first run's second rustc waits behind it", lambda: ask(13, "z", "A's again"), ["A's", "B's"]),
        )
        for name, step, expected in steps:
            if step() != expected or not within():
                wrong.append(f"raise: {name}")
        living.discard((11, "x"))
        if ask(12, "y", "B's") is not True or not within():
            wrong.append("raise: a waiting raise was not given the room when the first ended")
        ledger.release(12, "y")
        if ask(13, "z", "A's again") is not True or not within():
            wrong.append("raise: a run's second rustc of its heaviest crate was not raised again")
        ledger.release(13, "z")
        ledger.release(1, "a")
        ledger.release(2, "b")
        ledger.path.write_text('{"held": [{"pid": 3, "start": "c", "command": "old", "bytes": 5}], "waiting": []}',
                               encoding="utf-8")
        held = state()["held"]
        if held != [{"pid": 3, "start": "c", "command": "old", "bytes": 5, "raise": 0}]:
            wrong.append(f"raise: an earlier ledger's run was read as {held}")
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
        if state() != empty():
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
        case ["heavy", "--", *cmd] if cmd:
            run_heavy(cmd)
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
