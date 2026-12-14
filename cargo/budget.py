"""The memory every cargo run of a gate or a script builds within: the machine's memory less what the desktop keeps,
shared by the builds on the machine through a ledger, each run held to its own cap: on Linux a cgroup scope (the
kernel reclaims and throttles the build from its cap, `MemoryHigh`, and stops its own heaviest process only past it by
the dirty pages a slow disk may hold, never something outside it; a scope livelocked under `MemoryHigh` is stopped
with the same sentence), on Windows a job object
with a memory limit. A run is admitted by what the others use (their scopes' memory, the machine's MemAvailable less a
margin, each heaviest-crate raise held whole until its rustc ends, room for one more kept), a young run counted at its
cap; and on Linux every run's cargo and rustc take their threads from one machine-wide GNU make jobserver (a fifo), so
the cores are shared live and the young runs together are counted at most at the fifo's jobs and each run's own. A script that compiles nothing (FREE_SCRIPTS) takes no place at all.

Usage: budget.py run -- CMD...   (CMD under the budget; CHATKORD_BUDGET_GB sets this run's own ceiling, in GB, instead
                                 of the rule: the room every run is admitted by stays the machine's)
                                 (the tree's scripts/gate/budget.toml `heaviest_gb`, or CHATKORD_HEAVIEST_GB: what its
                                 heaviest crate takes, so the jobs beside it fit)
                                 (CHATKORD_RUN_GB: the most a light script takes, its whole reservation; set by a
                                 script that builds no heavy crate, so it never waits for a heavy build's room)
                                 (its `heaviest_crate`, rustc's name for that crate: on Linux a run reserves without
                                 it and each rustc of it waits for a raise by its GB, given back when it exits)
                                 (refused when the tree's mise.toml sets RUSTC_WRAPPER and the environment has none:
                                 outside mise's environment a build skips the compiler cache; an empty one is allowed)
       budget.py heavy -- CMD    (rustc.sh's: runs CMD, a rustc of the heaviest crate, within its run's raise)
       budget.py jobs            (GATE_BUILD_JOBS and GATE_CHECK_JOBS of a run alone on this machine)
       budget.py --self-test
"""
import json
import os
import shutil
import signal
import socket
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
# What one test build's link or lib rustc peaks at: the most of 3 measured builds' 40 rustcs was 1.14 GiB (screens test).
BUILD_JOB_PEAK = int(1.25 * GIB)
# What one clippy rustc peaks at.
CHECK_JOB_PEAK = 1 * GIB
# What one C++ compile of a dependency's own build (mediasoup's worker under ninja) peaks at: the most of 309 measured
# compiles was 585 MiB (p95 429 MiB), and the share of a run's
# memory such a build may take beside the rustc jobs cargo runs meanwhile. Its tool counts the cores it sees, not the
# jobs it was given, so the jobs are named in GATE_NATIVE_JOBS for the script that starts it.
NATIVE_JOB_PEAK = int(0.75 * GIB)
NATIVE_SHARE = 0.5
# What the machine keeps free beyond the runs' own use when it admits another: the desktop's swell, a run's ramp.
SAFETY_MARGIN = 3 * GIB
# A run is taken at its claim until it has run this long, since its memory has not shown yet; after it, at what its
# scope uses plus RUN_SLACK, the claim (its cap, which holds it) bounding both.
RAMP_SECONDS = 20
RUN_SLACK = GIB
# A tree whose one crate takes far more than a job says so here, `heaviest_gb`, so the jobs beside it fit.
TREE_FILE = Path("scripts/gate/budget.toml")
# A run that ended within this share of the budget, non-zero, is taken to have been stopped by it.
STOPPED_SHARE = 0.98
# How often a run that does not fit yet looks at the ledger again, and a running one at its scope's memory pressure.
POLL_SECONDS = 2
# A scope whose processes all wait on memory (`full avg10` of its memory.pressure) at least this share of the time,
# for this long without a break, is livelocked under its MemoryHigh and is stopped (a measured one sat at 92 %).
STALL_SHARE = 50.0
STALL_SECONDS = 60
# Scripts that compile (almost) nothing, by file name, and the GB a run of one reserves, whichever tree starts it: the
# one place that says so. CHATKORD_RUN_GB set by a person or a script wins.
# (test-image.sh's cargo build runs in the builder container, outside the run's scope, which builder.sh caps at the
# run's reservation with --memory: so the reservation is what its build may use, and its scope shows none of it.)
# The scripts of those that compile nothing at all: they take no place in the ledger and never wait, their scope's cap
# alone holding them.
FREE_SCRIPTS = frozenset({"deny.sh"})
LIGHT_SCRIPTS = {"deny.sh": 2, "test-image.sh": 4, "android.sh": 6}
# The ledger's version, which names its files: a copy of another version shares none with this one and sees its runs
# only in the available memory. A new entry field older copies may ignore needs no bump; one they must honour does.
LEDGER_VERSION = 5
# The first version whose files carry its number in their names.
FIRST_NAMED_VERSION = 3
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


def limits(total, override_gb):
    """The (room, own) byte limits of a run on a machine of `total` bytes: `own` is what the run itself may take
    (`override_gb` when given), `room` what the ledger measures free memory against for every run, the machine's rule
    unless this run's own is higher. A lower own limit therefore sizes this run alone and never shrinks the room the
    runs beside it and behind it wait on."""
    own = budget(total, override_gb)
    if override_gb is None:
        return own, own
    try:
        return max(budget(total, None), own), own
    except ValueError:
        return own, own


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


def share_of(free, limit, heavy, others=0):
    """The bytes a run admitted beside `limit - free` reserved bytes sizes its jobs on, or None when it must wait. The
    first run takes what is free less room for one more like it; with `others` runs held or waiting, a run takes its
    fair share, `limit` over the runs there would be, at least its floor, never more than is free, so a queue of
    runs each take what they can use and none the memory the rest need. Every reservation is at most what was free
    when it was made, so they never add to more than `limit`."""
    floor = floor_of(heavy, limit)
    if free < floor:
        return None
    if others:
        return min(free, max(floor, limit // (others + 1)))
    return free - floor if free - floor >= floor else min(free, max(floor, limit - floor))


def floor_of(heavy, limit):
    """The fewest free bytes a run whose heaviest crate takes `heavy` is admitted with, in a `limit`."""
    return min(heavy + BUILD_JOB_PEAK, limit)


def reservation(share, cores, heavy):
    """The bytes a run whose jobs are sized on `share` reserves: the heaviest crate plus what those jobs hold beside
    it, never more than `share`."""
    need = max(heavy + (jobs(share, cores, peak, heavy) - 1) * peak for peak in (BUILD_JOB_PEAK, CHECK_JOB_PEAK))
    return min(need, share)


def fair_cores(cores, runs):
    """The cores a run's jobs are sized on where there is no job fifo (Windows) when `runs` runs (itself included) hold
    the budget: its share of them, at least 2; a run alone keeps all of them."""
    return min(cores, max(2, cores // max(1, runs)))


# The variables that set how many threads a tool takes of its own, which no jobserver covers: nextest's tests (one per
# core otherwise) and rayon's pools (build tools, some linkers).
THREAD_VARIABLES = ("NEXTEST_TEST_THREADS", "RAYON_NUM_THREADS")


def thread_env(threads, environ):
    """The THREAD_VARIABLES the person did not set, each to `threads`."""
    return {name: str(threads) for name in THREAD_VARIABLES if not environ.get(name)}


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


def ledger_path(version=LEDGER_VERSION):
    """The file that lists the memory every running build has reserved and the runs waiting, in order."""
    return lock_path(version).with_suffix(".ledger")


class LedgerError(Exception):
    """The ledger holds what no run wrote."""


def open_private(path, flags):
    """Opens `path` for this user alone, never through a link someone else placed."""
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


def empty():
    """A ledger with no run in it."""
    return {"version": LEDGER_VERSION, "held": [], "waiting": [], "raises": []}


# Each list's entries' fields; a held run's `raise` is the most it may ask on top of `bytes` for its heaviest crate,
# and a raise is `held` once given, its `run` the scope it raises (absent from an older copy's). A held run that
# takes its jobs from the machine's fifo also has `own`, the bytes of
# the job its cargo runs without a token, and `pool`, those of the fifo's tokens, which every such run shares.
ENTRY_FIELDS = {
    "held": {"pid": int, "start": str, "command": str, "bytes": int, "raise": int, "since": int},
    "waiting": {"pid": int, "start": str, "command": str, "floor": int},
    "raises": {"pid": int, "start": str, "command": str, "bytes": int, "held": bool},
}


def entries_valid(state, lists):
    """Whether `state` is a dict with `lists`, each a list of entries with their typed fields; other fields of an
    entry are a newer copy's, kept as they are."""
    return isinstance(state, dict) and all(
        isinstance(state.get(name), list)
        and all(
            isinstance(entry, dict)
            and all(key in entry and type(entry[key]) is kind for key, kind in fields.items())
            for entry in state[name]
        )
        for name, fields in lists.items()
    )


class Ledger:
    """The builds on this machine: `held`, the caps {pid, start, command, bytes, raise, since} of the running ones,
    `waiting`, the runs {pid, start, command, floor} in the order they asked, `floor` the free bytes the run needs to be
    admitted at all, and `raises`, the heaviest crates' rustcs
    {pid, start, command, bytes, held} in the order they asked, given in that order while each fits. It is read and replaced whole,
    only under the lock of the machine's build lock file."""

    def __init__(self, path, lock_file, alive=lambda pid, start: start_time(pid) == start, avail=lambda: None,
                 use=lambda pid, start: None, resident=lambda pid, start: None, clock=time.time):
        """`avail()` is the bytes the machine has free by what is in use (None: not asked), `use(pid, start)` what a
        run's scope holds now (None: unknown), `resident(pid, start)` what the process `pid` and its descendants hold in
        memory now (None: unknown), `clock()` the time in seconds."""
        self.path = path
        self.lock_file = lock_file
        self.alive = alive
        self.avail = avail
        self.use = use
        self.resident = resident
        self.clock = clock

    def holds(self, state):
        """The bytes the runs in `state` take of the machine: each at its claim while it is young or its use is not
        known, after that at what its scope uses and `RUN_SLACK`, never above the claim (its cap holds it there). The
        young runs that share the fifo together at most at its tokens' bytes and each one's own job: the fifo bounds
        their compiles whatever their caps add to."""
        now = self.clock()
        total = caps = owns = pool = 0
        for entry in state["held"]:
            used = None if now - entry["since"] < RAMP_SECONDS else self.use(entry["pid"], entry["start"])
            if used is not None:
                total += min(entry["bytes"], used + RUN_SLACK)
            elif isinstance(entry.get("pool"), int) and isinstance(entry.get("own"), int):
                caps, owns, pool = caps + entry["bytes"], owns + entry["own"], max(pool, entry["pool"])
            else:
                total += entry["bytes"]
        return total + min(caps, pool + owns)

    def room(self, state, limit):
        """The bytes a run may take beside `state`: the budget less what the runs take, and, when this machine says
        what it has free, that less the margin, either less the raises now held, whose rustcs have yet to use them."""
        # A rustc's memory is already in its run's scope, which `holds` counts.
        asked = sum(max(0, entry["bytes"] - (self.resident(entry["pid"], entry["start"]) or 0))
                    for entry in state["raises"] if entry["held"])
        free = limit - self.holds(state)
        available = self.avail()
        if available is not None:
            free = min(free, available - SAFETY_MARGIN)
        return free - asked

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
        """The ledger's state, empty when there is no file; LedgerError when it holds anything else."""
        try:
            with os.fdopen(open_private(self.path, os.O_RDONLY), encoding="utf-8") as file:
                text = file.read()
        except FileNotFoundError:
            return empty()
        try:
            state = json.loads(text)
            if entries_valid(state, ENTRY_FIELDS) and set(state) == set(empty()) and state["version"] == LEDGER_VERSION:
                return state
        except json.JSONDecodeError:
            pass
        raise LedgerError(f"the build ledger {self.path} holds what no build wrote; delete it while no build runs")

    def admit(self, pid, start, command, limit, size, light=False, raise_bytes=0, prepare=lambda fresh: None,
              floor=0, pooled=None):
        """Takes this run's place in the queue, with its `floor` (the free bytes it needs); when `size(free bytes)`
        gives the (bytes, share) it takes, reserves them, with `raise_bytes` it may ask later, and returns that pair,
        else returns the commands it waits for. `free` is what is left once the runs ahead in the queue have their
        floors and room is kept for the largest raise, so a run behind goes first only when that delays none of them
        and the first raise in line always fits; a `light` run's is all that is free. `pooled`, (own, pool), says the
        run takes its jobs from the machine's fifo (`holds`). When it is admitted `prepare(fresh)` runs under the
        lock, `fresh` when no run held."""
        def change(state):
            held, waiting = state["held"], state["waiting"]
            ours = [index for index, entry in enumerate(waiting) if (entry["pid"], entry["start"]) == (pid, start)]
            if not ours:
                waiting.append({"pid": pid, "start": start, "command": command, "floor": floor})
                ours = [len(waiting) - 1]
            # What the runs use, not what they reserved, and the raise a rustc holds but has yet to fill.
            free = self.room(state, limit) - max([entry["raise"] for entry in held] + [raise_bytes])
            others = len(held) + len(waiting) - 1
            ahead = 0 if light else sum(entry["floor"] for entry in waiting[: ours[0]])
            sized = size(free - ahead, others)
            if sized is None:
                return state, [entry["command"] for entry in held + waiting[: ours[0]]]
            waiting.pop(ours[0])
            prepare(not held)
            held.append({"pid": pid, "start": start, "command": command, "bytes": sized[0], "raise": raise_bytes,
                         "since": int(self.clock()), **({} if pooled is None else dict(zip(("own", "pool"), pooled)))})
            return state, sized

        return self.update(change)

    def ask_raise(self, pid, start, command, size, limit, run="", cap=lambda raised: True):
        """Takes this rustc's place among the raises of its `run`; returns True when every raise ahead of it is held
        and its `size` fits beside what is held, which then holds it once `cap(bytes)` set the run's scope above its
        own by all that run's held raises, False when `cap` could not, else the commands it waits for."""
        def change(state):
            raises = state["raises"]
            ours = [index for index, entry in enumerate(raises) if (entry["pid"], entry["start"]) == (pid, start)]
            if not ours:
                raises.append({"pid": pid, "start": start, "command": command, "bytes": size, "held": False,
                               "run": run})
                ours = [len(raises) - 1]
            ahead = raises[: ours[0]]
            if all(entry["held"] for entry in ahead) and self.room(state, limit) >= size:
                raises[ours[0]]["held"] = True
                if not cap(run_raised(state, run)):
                    raises[ours[0]]["held"] = False
                    return state, False
                return state, True
            return state, [entry["command"] for entry in ahead] or ["the runs that hold the budget"]

        return self.update(change)

    def held_count(self):
        """How many runs hold memory now."""
        return self.update(lambda state: (state, len(state["held"])))

    def release(self, pid, start, cap=None):
        """Takes this run or rustc out, whether it holds memory or waits for it; for a rustc's raise, `cap(bytes)` then
        sets its run's scope to the raises the run still holds. Returns whether `cap` did (True without one)."""
        def change(state):
            runs = {entry.get("run") for entry in state["raises"] if (entry["pid"], entry["start"]) == (pid, start)}
            for name in ("held", "waiting", "raises"):
                state[name] = [entry for entry in state[name] if (entry["pid"], entry["start"]) != (pid, start)]
            return state, cap is None or all(cap(run_raised(state, run)) for run in runs)

        return self.update(change)


def run_raised(state, run):
    """The bytes the held raises of `run`'s rustcs add to its scope in `state`."""
    return sum(entry["bytes"] for entry in state["raises"] if entry["held"] and entry.get("run") == run)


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


def reserve(ledger, pid, start, command, limit, size, light=False, raise_bytes=0, sleep=time.sleep,
            prepare=lambda fresh: None, pooled=None):
    """Waits until `size` admits this run beside the other builds' reservations and the floors of the runs ahead of
    it, takes them, and returns its (bytes, share)."""
    return wait_for(lambda: ledger.admit(pid, start, command, limit, size, light, raise_bytes, prepare,
                                         getattr(size, "floor", 0), pooled), sleep)


def jobserver_path():
    """The machine's job fifo: GNU make's jobserver, which every run's cargo and rustc take their threads from, so the
    cores are shared live by all builds, whatever their count and when each started."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "chatkord-jobs.fifo" if runtime else Path(f"/tmp/chatkord-jobs-{os.getuid()}.fifo")


def open_jobserver(path, tokens, fresh):
    """Opens the job fifo for as long as this process lives, which keeps its tokens: made anew with `tokens` when
    `fresh` (no run holds the old, so a token lost with a killed run is lost no longer), else as the runs hold it.
    Called under the ledger's lock. Returns the descriptor to keep open."""
    if fresh:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        os.mkfifo(path, 0o600)
    # Read and write, so opening never waits for a peer; never blocking, so a full fifo is not waited on.
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    if fresh:
        os.write(descriptor, b"+" * tokens)
    return descriptor


def jobserver_env(path, environ):
    """The variable that points cargo and rustc at the job fifo; none when the person's environment already has a
    jobserver (a build run from `make -j`), whose tokens it then shares."""
    if "--jobserver-auth=" in environ.get("MAKEFLAGS", "") + environ.get("CARGO_MAKEFLAGS", ""):
        return {}
    return {"MAKEFLAGS": f"{environ.get('MAKEFLAGS', '')} -j --jobserver-auth=fifo:{path}"}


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

    def size(free, others=0):
        share = share_of(min(free, limit), limit, heavy, others)
        return None if share is None else (reservation(share, cores, heavy), share)

    size.floor = floor_of(heavy, limit)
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


def script_cap(cmd, environ):
    """The CHATKORD_RUN_GB value of a run of `cmd`: the person's, else its LIGHT_SCRIPTS entry when `cmd` runs one of
    those by name (`bash NAME ...`, as guarded.sh starts it), else None."""
    if environ.get("CHATKORD_RUN_GB"):
        return environ["CHATKORD_RUN_GB"]
    if len(cmd) > 1 and Path(cmd[0]).stem in ("bash", "sh") and Path(cmd[1]).name in LIGHT_SCRIPTS:
        return str(LIGHT_SCRIPTS[Path(cmd[1]).name])
    return None


def memory_status():
    """This machine's (physical memory, memory available without swapping) in bytes."""
    if sys.platform.startswith("linux"):
        fields = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            name, _, rest = line.partition(":")
            fields[name] = int(rest.split()[0]) * 1024
        if "MemTotal" not in fields or "MemAvailable" not in fields:
            raise SystemExit("FAIL: /proc/meminfo has no MemTotal or MemAvailable")
        return fields["MemTotal"], fields["MemAvailable"]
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
        return status.ullTotalPhys, status.ullAvailPhys
    raise SystemExit("FAIL: the build budget knows Linux and Windows only")


def script_free(cmd, environ):
    """Whether `cmd` runs one of FREE_SCRIPTS by name, with no CHATKORD_RUN_GB of its own set above its table's cap."""
    return (len(cmd) > 1 and Path(cmd[0]).stem in ("bash", "sh") and Path(cmd[1]).name in FREE_SCRIPTS
            and not environ.get("CHATKORD_RUN_GB"))


def total_memory():
    """This machine's physical memory in bytes."""
    return memory_status()[0]


def memory_available():
    """The bytes this machine has free without swapping, which counts the page cache a build gives back."""
    return memory_status()[1]


def scope_use(pid, start):
    """What the scope of the run `pid` started at `start` holds now, less the page cache the kernel takes back first
    (its inactive files), or None when it cannot be read (not Linux, no scope yet, gone)."""
    if not sys.platform.startswith("linux"):
        return None
    folder = scope_folder(f"chatkord-build-{pid}-{start}")
    try:
        current = int((folder / "memory.current").read_text(encoding="utf-8"))
        stat = dict(line.split() for line in (folder / "memory.stat").read_text(encoding="utf-8").splitlines())
        return current - int(stat.get("inactive_file", 0))
    except (OSError, ValueError):
        return None


def scope_folder(unit):
    """The cgroup folder of the run's scope `unit`."""
    uid = os.getuid()
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{unit}.scope")


def full_pressure(text):
    """The `full avg10` of a memory.pressure file's `text`: the share of the last ten seconds every process of the
    cgroup waited on memory, or None when it says none."""
    for line in text.splitlines():
        kind, *fields = line.split()
        if kind == "full":
            values = dict(field.split("=", 1) for field in fields)
            try:
                return float(values["avg10"])
            except (KeyError, ValueError):
                return None
    return None


class StallWatch:
    """Tells a scope livelocked under its MemoryHigh, every process waiting on reclaim, from one that only passes
    through pressure: stalled once `full avg10` stayed at least STALL_SHARE for STALL_SECONDS."""

    def __init__(self):
        self.since = None

    def stalled(self, now, full):
        """Takes one sample, `full` (None: unread) at `now` seconds; says whether the scope is stalled."""
        if full is None or full < STALL_SHARE:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= STALL_SECONDS


def wait_unstalled(child, unit, clock=time.monotonic):
    """Waits for `child`, the scope's first process, and returns its code; stops the scope when it stalls on memory,
    returning None."""
    watch = StallWatch()
    while True:
        try:
            return child.wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        try:
            full = full_pressure((scope_folder(unit) / "memory.pressure").read_text(encoding="utf-8"))
        except OSError:
            full = None
        if watch.stalled(clock(), full):
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            child.wait()
            return None


def process_tree_use(pid, start):
    """What the process `pid` started at `start` and every process under it hold in memory (resident, from /proc), or
    None when it cannot be read (not Linux, gone, or a reused pid)."""
    if not sys.platform.startswith("linux") or start_time(pid) != start:
        return None
    parents = {}
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            fields = (folder / "stat").read_text(encoding="utf-8").rpartition(")")[2].split()
            pages = int(fields[21])
            parents[int(folder.name)] = (int(fields[1]), pages)
        except (OSError, ValueError, IndexError):
            continue
    tree = {pid}
    grew = True
    while grew:
        grew = False
        for child, (parent, _) in parents.items():
            if parent in tree and child not in tree:
                tree.add(child)
                grew = True
    return sum(parents[member][1] for member in tree if member in parents) * os.sysconf("SC_PAGE_SIZE")


def lock_path(version=LEDGER_VERSION):
    """The file whose lock is held while a build reads or changes the ledger of `version`: a version before the first
    named one has the one name every such copy of this script used."""
    named = version >= FIRST_NAMED_VERSION
    if sys.platform == "win32":
        folder = Path(os.environ["LOCALAPPDATA"]) / "chatkord"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / (f"build-v{version}.lock" if named else "build.lock")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / (f"chatkord-build-v{version}.lock" if named else "chatkord-build.lock")
    return Path(f"/tmp/chatkord-build-{os.getuid()}" + (f"-v{version}" if named else "") + ".lock")


def stopped_sentence(limit):
    """The one line a person reads when the budget stopped the build."""
    return (
        f"FAIL: the build passed its {limit / GIB:.1f} GB memory budget and was stopped; "
        "close something, or set CHATKORD_BUDGET_GB or fewer jobs"
    )


def set_jobs(limit, cores, heavy, threads=None, environ=None):
    """Sets in `environ` (this process's) the job counts the person did not set from `limit`, and, given `threads`,
    the THREAD_VARIABLES they did not set; names the job counts in CHATKORD_BUDGET_JOBS."""
    environ = os.environ if environ is None else environ
    chosen = []
    for name, peak, room in (("CARGO_BUILD_JOBS", BUILD_JOB_PEAK, limit), ("GATE_BUILD_JOBS", BUILD_JOB_PEAK, limit),
                             ("GATE_CHECK_JOBS", CHECK_JOB_PEAK, limit),
                             ("GATE_NATIVE_JOBS", NATIVE_JOB_PEAK, int(limit * NATIVE_SHARE))):
        if not environ.get(name):
            environ[name] = str(jobs(room, cores, peak, heavy if room == limit else 0))
            chosen.append(name)
    if threads is not None:
        environ.update(thread_env(threads, environ))
    # Another machine, such as Podman's on Windows, sizes the jobs it was not given by a person.
    environ["CHATKORD_BUDGET_JOBS"] = " ".join(chosen)


# Cargo commands that start no compiler: they need no reservation, so they never queue behind a build.
NO_COMPILE = frozenset({"metadata", "tree", "fetch", "fmt", "locate-project", "pkgid", "deny", "search", "version", "clean",
                        "update", "generate-lockfile", "verify-project", "help"})


def compiles(cmd):
    """Whether `cmd` may start a compiler: anything but a cargo command in NO_COMPILE."""
    words = [word for word in cmd[1:] if not word.startswith(("-", "+"))]
    return not (Path(cmd[0]).stem == "cargo" and words and words[0] in NO_COMPILE)


def skips_cache(mise, environ):
    """Whether a build would bypass the compiler cache: the tree's mise.toml (parsed) sets RUSTC_WRAPPER and the
    environment has none, not even an empty one (that is a person's choice of no cache)."""
    return "RUSTC_WRAPPER" in mise.get("env", {}) and "RUSTC_WRAPPER" not in environ


def tree_mise(start=None):
    """The nearest mise.toml at or above `start` (default: the current folder), read, or {} when there is none."""
    here = Path(start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / "mise.toml").is_file():
            return tomllib.loads((folder / "mise.toml").read_text(encoding="utf-8"))
    return {}


CACHE_UNIT = "chatkord-sccache"
SCCACHE_PORT = 4226


def cache_server_answers(environ):
    """Whether a compiler cache server answers on its port (sccache's default, or SCCACHE_SERVER_PORT)."""
    try:
        port = int(environ.get("SCCACHE_SERVER_PORT") or SCCACHE_PORT)
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except (OSError, ValueError):
        return False


def cache_server_command(platform, environ, answers):
    """The command that starts the compiler cache's server in its own uncapped unit, or None when it is not needed:
    a run's capped scope must never hold it, as it outlives the run and every later compile waits on that cap."""
    wrapper = environ.get("RUSTC_WRAPPER", "")
    if platform != "linux" or Path(wrapper).stem != "sccache" or answers:
        return None
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={CACHE_UNIT}", "--", wrapper,
            "--start-server"]


def start_cache_server(environ):
    """Starts the compiler cache's server outside every run's scope when this run chains it and none answers."""
    command = cache_server_command(sys.platform, environ, cache_server_answers(environ))
    if command is not None and shutil.which("systemd-run") is not None:
        subprocess.run(command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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
    if skips_cache(tree_mise(), os.environ):
        raise SystemExit("FAIL: this tree builds through its compiler cache, which only mise's environment sets: "
                         "start the build as `mise run guarded -- cargo ...`")
    start_cache_server(os.environ)
    try:
        room, total = limits(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))
        cap = run_cap(script_cap(cmd, os.environ), total)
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
    ledger = Ledger(ledger_path(), lock_path(), avail=memory_available, use=scope_use, resident=process_tree_use)
    unit = f"chatkord-build-{pid}-{start}"
    child = None
    free_run = script_free(cmd, os.environ)
    try:
        kept = []
        # Windows has no fifo: its runs divide the cores by their count when they start.
        prepare = (lambda fresh: kept.append(open_jobserver(jobserver_path(), cores - 1, fresh))) \
            if sys.platform != "win32" else (lambda fresh: None)
        if free_run:
            need = share = cap
        else:
            # A run whose jobs all come from the fifo shares its tokens' memory with every other such run.
            pooled = (heavy, (cores - 1) * BUILD_JOB_PEAK) if sys.platform != "win32" and cap is None else None
            need, share = reserve(ledger, pid, start, " ".join(sys.argv[1:]), room, sizer(total, cores, heavy, cap),
                                  light=cap is not None, raise_bytes=raise_bytes, prepare=prepare, pooled=pooled)
        os.environ["CHATKORD_BUDGET"] = str(need)
        if kept:
            os.environ.update(jobserver_env(jobserver_path(), os.environ))
        os.environ.update(wrapper_env(crate, unit, raise_bytes, os.environ))
        threads = fair_cores(cores, 1 if free_run else ledger.held_count())
        set_jobs(share, cores if kept or free_run else threads, heavy, threads)
        if sys.platform == "win32":
            code = run_in_job(cmd, need)
        else:
            if shutil.which("systemd-run") is None:
                raise SystemExit("FAIL: systemd-run is required for the build's memory budget")
            high, ceiling = scope_limits(need, dirty_settings())
            child = subprocess.Popen(
                ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
                 "-p", f"MemoryHigh={high}", "-p", f"MemoryMax={ceiling}", "-p", "MemorySwapMax=0", "-p", "MemoryZSwapMax=0",
                 # Only the process the kernel picks is stopped, so this guard lives to say why.
                 "-p", "OOMPolicy=continue", "--",
                 sys.executable, "-I", os.path.abspath(__file__), "inside", "--", *cmd],
            )
            code = wait_unstalled(child, unit)
            if code is None:
                print(stopped_sentence(need), file=sys.stderr)
                code = 1
    except LedgerError as error:
        raise SystemExit(f"FAIL: {error}") from None
    finally:
        if child is not None and child.poll() is None:
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # The scope may not exist yet.
            child.terminate()
            child.wait()
        if not free_run:
            ledger.release(pid, start)
    sys.exit(code)


def dirty_settings():
    """The kernel's writeback limits, (`vm.dirty_ratio`, `vm.dirty_bytes`), each 0 when unset or unreadable."""
    values = []
    for name in ("dirty_ratio", "dirty_bytes"):
        try:
            values.append(int(Path("/proc/sys/vm", name).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            values.append(0)
    return tuple(values)


def scope_limits(need, vm):
    """The scope's (`MemoryHigh`, `MemoryMax`) for a run of `need` bytes: the kernel reclaims and throttles writers
    from `need`, and kills only past it by the dirty pages a slow disk may still hold, `vm` being `dirty_settings()`.
    The ledger keeps counting `need`: the headroom is page cache the kernel frees, never memory reserved."""
    ratio, dirty_bytes = vm
    allowance = dirty_bytes if dirty_bytes > 0 else need * ratio // 100
    return need, need + min(allowance, need)


def set_cap(unit, need):
    """Sets the run's scope's memory limits for `need` bytes; says whether it did."""
    high, ceiling = scope_limits(need, dirty_settings())
    return subprocess.run(
        ["systemctl", "--user", "set-property", "--runtime", f"{unit}.scope",
         f"MemoryHigh={high}", f"MemoryMax={ceiling}"],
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
    """Runs `cmd`, a rustc of the heaviest crate, once its run's raise is held: the ledger and the scope's cap
    together, under the ledger's lock, the cap the run's own and every raise its rustcs hold; both go back when it
    ends, so the cap never stands above what the ledger holds nor below what a rustc still running was given."""
    size = int(os.environ["CHATKORD_BUDGET_RAISE"])
    unit = os.environ["CHATKORD_BUDGET_UNIT"]
    pid = os.getpid()
    start = start_time(pid)
    if start is None:
        raise SystemExit("FAIL: this rustc cannot tell its own start time, which its raise is known by")
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda number, frame: sys.exit(128 + number))
    ledger = Ledger(ledger_path(), lock_path(), avail=memory_available, use=scope_use, resident=process_tree_use)
    total = limits(total_memory(), os.environ.get("CHATKORD_BUDGET_GB"))[0]
    raised = False
    base = int(os.environ["CHATKORD_BUDGET"])
    # The run's other rustcs of this crate may hold raises too: the scope is set to all of them, under the lock.
    cap = lambda bytes_raised: set_cap(unit, base + bytes_raised)
    try:
        raised = wait_for(lambda: ledger.ask_raise(pid, start, f"rustc {os.environ['CHATKORD_HEAVIEST_CRATE']}", size,
                                                   total, run=unit, cap=cap))
        if not raised:
            raise SystemExit("FAIL: the build's memory cap could not be raised for its heaviest crate")
        # Open descriptors kept: cargo's jobserver is a pipe rustc inherits, without which it sizes its own threads.
        code = subprocess.run(cmd, check=False, close_fds=False, preexec_fn=die_with(pid)).returncode
    except LedgerError as error:
        raise SystemExit(f"FAIL: {error}") from None
    finally:
        lowered = ledger.release(pid, start, cap=cap if raised else None)
        if not lowered:
            subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], check=False)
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
        (24 * GIB, 24 * GIB, 2 * GIB, 22 * GIB - BUILD_JOB_PEAK),
        (24 * GIB, 24 * GIB, 13 * GIB, 13 * GIB + BUILD_JOB_PEAK),
        (int(16.7 * GIB), 23 * GIB, 9 * GIB, 14 * GIB - BUILD_JOB_PEAK),
        (10 * GIB, 24 * GIB, 2 * GIB, 8 * GIB - BUILD_JOB_PEAK),
        (6 * GIB, 24 * GIB, 2 * GIB, 6 * GIB),
        (3 * GIB, 24 * GIB, 2 * GIB, None),
        (8 * GIB, 8 * GIB, 9 * GIB, 8 * GIB),
    ):
        got = share_of(free, limit, heavy)
        if got != expected:
            wrong.append(f"share_of({free}, {limit}, {heavy}) = {got}, expected {expected}")
    for share, cores, heavy, expected in (
        (12 * GIB, 12, 9 * GIB, 12 * GIB),
        (24 * GIB, 12, 9 * GIB, 9 * GIB + 11 * BUILD_JOB_PEAK),
        (60 * GIB, 12, 9 * GIB, 9 * GIB + 11 * BUILD_JOB_PEAK),
        (60 * GIB, 4, 9 * GIB, 9 * GIB + 3 * BUILD_JOB_PEAK),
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
        (["cargo", "clean", "-p", "ui-slint"], False),
        (["cargo", "build", "-p", "ui"], True),
        (["cargo", "nextest", "run"], True),
        (["bash", "metadata"], True),
        (["cargo"], True),
    ):
        if compiles(cmd) != expected:
            wrong.append(f"compiles({cmd}) = {compiles(cmd)}, expected {expected}")
    for mise, environ, expected in (
        ({"env": {"RUSTC_WRAPPER": "{{ x }}"}}, {}, True),
        ({"env": {"RUSTC_WRAPPER": "{{ x }}"}}, {"RUSTC_WRAPPER": ""}, False),
        ({"env": {"RUSTC_WRAPPER": "{{ x }}"}}, {"RUSTC_WRAPPER": "sccache"}, False),
        ({"env": {"OTHER": "1"}}, {}, False),
        ({}, {}, False),
    ):
        if skips_cache(mise, environ) != expected:
            wrong.append(f"skips_cache({mise}, {environ}) = {not expected}, expected {expected}")
    wrong.extend(self_test_ledger())
    wrong.extend(self_test_raise())
    wrong.extend(self_test_fair())
    wrong.extend(self_test_cores())
    wrong.extend(self_test_jobserver())
    wrong.extend(self_test_free())
    wrong.extend(self_test_threads())
    wrong.extend(self_test_queue())
    wrong.extend(self_test_slots())
    wrong.extend(self_test_scope_limits())
    wrong.extend(self_test_run_raises())
    wrong.extend(self_test_stall())
    wrong.extend(self_test_cache_server())
    return wrong


def self_test_run_raises():
    """Checks that a run's scope holds every raise its heaviest crate's rustcs hold at once (clippy's lib and test
    checks of one crate run side by side), set under the ledger's lock: the first to end leaves the other's."""
    wrong = []
    limit, raise_bytes = 44 * GIB, 9 * GIB
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "c.ledger", Path(folder) / "c.lock", lambda pid, start: True)
        caps = []
        cap = lambda raised: caps.append(raised) or True
        ask = lambda pid, run: ledger.ask_raise(pid, str(pid), "rustc ui_slint", raise_bytes, limit, run=run, cap=cap)
        steps = (
            ("the lib check is raised", lambda: ask(11, "u"), raise_bytes),
            ("the test check beside it adds its raise", lambda: ask(12, "u"), 2 * raise_bytes),
            ("another run's rustc leaves this one's cap", lambda: ask(13, "v"), raise_bytes),
            ("the lib check's end keeps the test check's raise", lambda: ledger.release(11, "11", cap=cap),
             raise_bytes),
            ("the test check's end lowers the cap to the run's own", lambda: ledger.release(12, "12", cap=cap), 0),
        )
        for name, step, expected in steps:
            caps.clear()
            if step() is False or caps != [expected]:
                wrong.append(f"run raises: {name}: the cap was raised by {caps}, expected [{expected}]")
        refused = ledger.ask_raise(14, "14", "rustc ui_slint", raise_bytes, limit, run="u", cap=lambda raised: False)
        if refused is not False:
            wrong.append("run raises: a raise the scope did not take was answered as held")
        if any(entry["held"] for entry in ledger.update(lambda state: (state, state))["raises"] if entry["pid"] == 14):
            wrong.append("run raises: a raise the scope did not take stayed held")
    return wrong


def self_test_cache_server():
    """Checks who starts the compiler cache's server: a Linux run chaining sccache with no server answering, in its
    own uncapped unit, and nobody else."""
    wrong = []
    sccache = {"RUSTC_WRAPPER": "/usr/bin/sccache"}
    for name, platform, environ, answers, expected in (
        ("none answering", "linux", sccache, False, True),
        ("one answering", "linux", sccache, True, False),
        ("another wrapper", "linux", {"RUSTC_WRAPPER": "/usr/bin/other"}, False, False),
        ("no wrapper", "linux", {}, False, False),
        ("an empty wrapper", "linux", {"RUSTC_WRAPPER": ""}, False, False),
        ("another system", "win32", sccache, False, False),
    ):
        command = cache_server_command(platform, environ, answers)
        if (command is not None) != expected:
            wrong.append(f"cache server: {name} gave {command}")
    command = cache_server_command("linux", sccache, False) or []
    if "--scope" not in command or f"--unit={CACHE_UNIT}" not in command or command[-2:] != ["/usr/bin/sccache", "--start-server"]:
        wrong.append(f"cache server: its own scope and the server's start are not in {command}")
    if any(word.startswith("MemoryMax") or word.startswith("MemoryHigh") for word in command):
        wrong.append(f"cache server: its unit is capped in {command}")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        if not cache_server_answers({"SCCACHE_SERVER_PORT": str(port)}):
            wrong.append("cache server: a listening port was not taken as an answer")
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    if cache_server_answers({"SCCACHE_SERVER_PORT": str(port)}):
        wrong.append("cache server: a closed port was taken as an answer")
    return wrong


def self_test_stall():
    """Checks the stall watch: a scope whose processes all wait on memory for STALL_SECONDS is stopped, a burst of
    pressure or an unreadable scope never is."""
    wrong = []
    for name, samples, expected in (
        ("a livelock under MemoryHigh", [(t, 92.0) for t in range(0, STALL_SECONDS + 2, POLL_SECONDS)], True),
        ("a burst that eases", [(t, 92.0 if t % 40 < 30 else 10.0) for t in range(0, 4 * STALL_SECONDS, POLL_SECONDS)],
         False),
        ("an unreadable scope", [(t, None) for t in range(0, 4 * STALL_SECONDS, POLL_SECONDS)], False),
        ("a stall just short of the limit", [(t, 92.0) for t in range(0, STALL_SECONDS - POLL_SECONDS, POLL_SECONDS)],
         False),
    ):
        watch = StallWatch()
        if any([watch.stalled(now, full) for now, full in samples]) != expected:
            wrong.append(f"stall: {name} was not answered {expected}")
    for text, expected in (
        ("some avg10=95.00 avg60=90.00 avg300=40.00 total=1\nfull avg10=92.00 avg60=88.00 avg300=30.00 total=1\n",
         92.0),
        ("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", None),
        ("", None),
    ):
        if full_pressure(text) != expected:
            wrong.append(f"stall: full_pressure({text!r}) = {full_pressure(text)}, expected {expected}")
    return wrong


def self_test_scope_limits():
    """Checks the scope's two limits: reclaim starts at the run's memory, the kill only past it by the dirty allowance."""
    wrong = []
    for need, vm, expected in (
        (10 * GIB, (40, 0), (10 * GIB, 14 * GIB)),
        (10 * GIB, (10, 0), (10 * GIB, 11 * GIB)),
        (10 * GIB, (40, GIB), (10 * GIB, 11 * GIB)),
        (10 * GIB, (0, 0), (10 * GIB, 10 * GIB)),
        (10 * GIB, (100, 0), (10 * GIB, 20 * GIB)),
        (10 * GIB, (40, 64 * GIB), (10 * GIB, 20 * GIB)),
    ):
        if scope_limits(need, vm) != expected:
            wrong.append(f"scope_limits({need}, {vm}) = {scope_limits(need, vm)}, expected {expected}")
    if sys.platform.startswith("linux") and not all(value >= 0 for value in dirty_settings()):
        wrong.append("dirty_settings read a negative value")
    return wrong


def self_test_slots():
    """Checks that four slot builds started together on the 12-core machine with a 44 GiB budget and a heaviest crate
    of 10 GiB are all admitted at once, and that their heavy rustcs are raised in order while each fits."""
    wrong = []
    limit, cores = 44 * GIB, 12
    heavy, raise_bytes = heavy_plan("linux", "ui_slint", 10 * GIB, None)
    size = sizer(limit, cores, heavy)
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "s.ledger", Path(folder) / "s.lock", lambda pid, start: True,
                        avail=lambda: 51 * GIB, clock=lambda: 1000.0)
        for pid in range(1, 5):
            got = ledger.admit(pid, str(pid), f"slot {pid}", limit, size, raise_bytes=raise_bytes, floor=size.floor,
                               pooled=(heavy, (cores - 1) * BUILD_JOB_PEAK))
            if isinstance(got, list):
                wrong.append(f"slots: slot {pid} of 4 waited for {got}")
        if ledger.ask_raise(11, "x", "rustc ui_slint", raise_bytes, limit) is not True:
            wrong.append("slots: the first heavy rustc of four slots waited for its raise")
        # The fifo's jobs and the four runs' own take 18.75 GiB: a second raise fits beside the first, a third not.
        if ledger.ask_raise(12, "y", "second", raise_bytes, limit) is not True:
            wrong.append("slots: a second heavy rustc waited with room for its raise")
        if ledger.ask_raise(13, "z", "third", raise_bytes, limit) != ["rustc ui_slint", "second"]:
            wrong.append("slots: a third heavy rustc was raised past the budget")
        if ledger.room(ledger.update(lambda state: (state, state)), limit) < 0:
            wrong.append("slots: the raises took the room below zero")
    return wrong


def self_test_raise():
    """Checks the heaviest crate's raise: who raises, the wrapper's variables and words, and two runs' rustcs both
    asking, the second given the room once the first ends while the ledger never holds past the budget."""
    wrong = []
    for platform, crate, cap, expected in (
        ("linux", "ui_slint", None, (BUILD_JOB_PEAK, 9 * GIB - BUILD_JOB_PEAK)),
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
    if sys.platform.startswith("linux") and process_tree_use(os.getpid(), start_time(os.getpid())) in (None, 0):
        wrong.append("process_tree_use(own pid) read nothing")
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
    eight = lambda free, others=0: (8 * GIB, 8 * GIB) if free >= 4 * GIB else None
    with tempfile.TemporaryDirectory() as folder:
        living = {(1, "a"), (2, "b"), (3, "c"), (11, "x"), (12, "y"), (13, "z")}
        ledger = Ledger(Path(folder) / "r.ledger", Path(folder) / "r.lock",
                        alive=lambda pid, start: (pid, start) in living)
        state = lambda: ledger.update(lambda state: (state, state))
        within = lambda: sum(entry["bytes"] for entry in state()["held"] + [r for r in state()["raises"] if r["held"]]) <= limit
        admit = lambda pid, start, name, **extra: ledger.admit(pid, start, name, limit, eight, **extra)
        ask = lambda pid, start, name: ledger.ask_raise(pid, start, name, 7 * GIB, limit)
        steps = (
            ("a run is admitted", lambda: admit(1, "a", "A", raise_bytes=7 * GIB), (8 * GIB, 8 * GIB)),
            ("a second fits beside it", lambda: admit(2, "b", "B", raise_bytes=7 * GIB), (8 * GIB, 8 * GIB)),
            ("the first run's rustc is raised", lambda: ask(11, "x", "A's"), True),
            ("a third waits while the raise holds the rest", lambda: admit(3, "c", "C"), ["A", "B"]),
            ("the second run's rustc waits", lambda: ask(12, "y", "B's"), ["A's"]),
            ("the first run's second rustc waits behind it", lambda: ask(13, "z", "A's again"), ["A's", "B's"]),
        )
        for name, step, expected in steps:
            if step() != expected or not within():
                wrong.append(f"raise: {name}")
        before = ledger.room(state(), limit)
        used = {11: 3 * GIB}
        ledger.resident = lambda pid, start: used.get(pid)
        if ledger.room(state(), limit) - before != 3 * GIB:
            wrong.append("raise: a rustc's own memory was deducted from its raise a second time")
        used[11] = 9 * GIB
        if ledger.room(state(), limit) - before != 7 * GIB:
            wrong.append("raise: a rustc past its raise took the room below zero")
        ledger.resident = lambda pid, start: None
        living.discard((11, "x"))
        if ask(12, "y", "B's") is not True or not within():
            wrong.append("raise: a waiting raise was not given the room when the first ended")
        ledger.release(12, "y")
        if ask(13, "z", "A's again") is not True or not within():
            wrong.append("raise: a run's second rustc of its heaviest crate was not raised again")
        ledger.release(13, "z")
        ledger.release(1, "a")
        ledger.release(2, "b")
    return wrong


def self_test_jobserver():
    """Checks the machine's job fifo: its tokens live as long as a run holds it, a lone run starts it anew."""
    wrong = []

    def tokens(path):
        reader = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        count = 0
        try:
            while os.read(reader, 1):
                count += 1
        except BlockingIOError:
            pass
        finally:
            os.close(reader)
        return count

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "jobs.fifo"
        first = open_jobserver(path, 11, True)
        second = open_jobserver(path, 11, False)
        os.close(first)
        # The first run ended with its descriptor: the second's keeps the tokens.
        if tokens(path) != 11:
            wrong.append("jobserver: the tokens did not outlive the run that made them")
        os.write(second, b"+" * 11)
        os.close(second)
        # No run holds it now; a token a killed run never gave back is not counted in the next one's.
        again = open_jobserver(path, 11, True)
        if tokens(path) != 11:
            wrong.append("jobserver: a run alone did not start the fifo anew with its tokens")
        os.close(again)
    for environ, expected in (
        ({}, {"MAKEFLAGS": " -j --jobserver-auth=fifo:/j"}),
        ({"MAKEFLAGS": "-k"}, {"MAKEFLAGS": "-k -j --jobserver-auth=fifo:/j"}),
        ({"MAKEFLAGS": " -j --jobserver-auth=3,4"}, {}),
        ({"CARGO_MAKEFLAGS": "--jobserver-auth=fifo:/x"}, {}),
    ):
        if jobserver_env("/j", environ) != expected:
            wrong.append(f"jobserver_env({environ}) = {jobserver_env('/j', environ)}, expected {expected}")
    calls = []
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "j.ledger", Path(folder) / "j.lock", lambda pid, start: True)
        one = lambda free, others=0: (10 * GIB, 10 * GIB) if free >= 10 * GIB else None
        ledger.admit(1, "1", "A", 24 * GIB, one, prepare=calls.append)
        ledger.admit(2, "2", "B", 24 * GIB, one, prepare=calls.append)
        ledger.admit(3, "3", "C", 24 * GIB, one, prepare=calls.append)
        if calls != [True, False]:
            wrong.append(f"jobserver: prepare got {calls}, expected the first run fresh, the second not, the waiting third none")
    if LIGHT_SCRIPTS["test-image.sh"] * GIB < 2 * BUILD_JOB_PEAK:
        wrong.append("a container build's cap holds less than a job beside its heaviest")
    return wrong


def self_test_free():
    """Checks which scripts take no place in the ledger."""
    wrong = []
    for cmd, environ, expected in (
        (["bash", "/t/tools/gate/deny.sh"], {}, True),
        (["bash", "deny.sh"], {"CHATKORD_RUN_GB": "3"}, False),
        (["bash", "scripts/test-image.sh"], {}, False),
        (["bash", "scripts/gate/codegen.sh"], {}, False),
        (["cargo", "deny.sh"], {}, False),
        (["bash"], {}, False),
    ):
        if script_free(cmd, environ) != expected:
            wrong.append(f"script_free({cmd}, {environ}) = {script_free(cmd, environ)}, expected {expected}")
    for name in FREE_SCRIPTS:
        if name not in LIGHT_SCRIPTS:
            wrong.append(f"{name} takes no ledger place and has no cap")
    return wrong


def self_test_threads():
    """Checks the thread variables a run sets from its core share."""
    wrong = []
    for environ, expected in (
        ({}, {"NEXTEST_TEST_THREADS": "4", "RAYON_NUM_THREADS": "4"}),
        ({"NEXTEST_TEST_THREADS": "2"}, {"RAYON_NUM_THREADS": "4"}),
        ({"NEXTEST_TEST_THREADS": "2", "RAYON_NUM_THREADS": "1"}, {}),
    ):
        if thread_env(4, environ) != expected:
            wrong.append(f"thread_env(4, {environ}) = {thread_env(4, environ)}, expected {expected}")
    # What a run sets for its child, whole: jobs of its share, threads of its cores, and the person's own kept.
    env = {"NEXTEST_TEST_THREADS": "2", "GATE_BUILD_JOBS": "9"}
    set_jobs(12 * GIB, 12, GIB, 3, env)
    if (env["NEXTEST_TEST_THREADS"], env["RAYON_NUM_THREADS"], env["GATE_BUILD_JOBS"]) != ("2", "3", "9"):
        wrong.append(f"set_jobs left the thread variables as {env}")
    if env["CHATKORD_BUDGET_JOBS"] != "CARGO_BUILD_JOBS GATE_CHECK_JOBS GATE_NATIVE_JOBS":
        wrong.append(f"set_jobs named {env['CHATKORD_BUDGET_JOBS']!r} as the jobs it chose")
    # The C++ compiles of a dependency's build take their own, larger peak, in half the memory.
    if env.get("GATE_NATIVE_JOBS") != str(jobs(6 * GIB, 12, NATIVE_JOB_PEAK)) or env.get("GATE_NATIVE_JOBS") == "12":
        wrong.append(f"set_jobs sized the native jobs at {env.get('GATE_NATIVE_JOBS')} in 12 GB")
    bare = {}
    set_jobs(12 * GIB, 12, GIB, None, bare)
    if "NEXTEST_TEST_THREADS" in bare:
        wrong.append("set_jobs set threads it was not given")
    return wrong


def self_test_cores():
    """Checks that runs side by side share the cores."""
    wrong = []
    for cores, runs, expected in ((12, 1, 12), (12, 2, 6), (12, 3, 4), (12, 4, 3), (12, 7, 2), (12, 0, 12), (1, 3, 1)):
        if fair_cores(cores, runs) != expected:
            wrong.append(f"fair_cores({cores}, {runs}) = {fair_cores(cores, runs)}, expected {expected}")
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "c.ledger", Path(folder) / "c.lock", lambda pid, start: True)
        for pid in (1, 2, 3):
            ledger.admit(pid, str(pid), f"R{pid}", 24 * GIB, lambda free, others=0: (2 * GIB, 2 * GIB))
        # Four runs of 12 cores: the jobs of each follow its share of the cores, not the 12 of the machine.
        if ledger.held_count() != 3 or jobs(24 * GIB, fair_cores(12, 4), BUILD_JOB_PEAK) != 3:
            wrong.append("cores: three held and a fourth did not size its jobs on a quarter of the cores")
    return wrong


def self_test_fair():
    """Checks the fair share, the light scripts and the room a light run leaves."""
    wrong = []
    limit = 24 * GIB
    for free, others, expected in (
        (10 * GIB, 0, 8 * GIB - BUILD_JOB_PEAK),
        (10 * GIB, 3, 6 * GIB),
        (20 * GIB, 3, 6 * GIB),
        (20 * GIB, 1, 12 * GIB),
        (5 * GIB, 1, 5 * GIB),
        (3 * GIB, 3, None),
    ):
        if share_of(free, limit, 2 * GIB, others) != expected:
            wrong.append(f"share_of({free}, {limit}, {2 * GIB}, {others}) = {share_of(free, limit, 2 * GIB, others)}")
    # Five runs queued on a machine of 24 GiB: each takes its share, together never more than the limit.
    size = sizer(limit, 12, 2 * GIB)
    held = 0
    for index in range(5):
        got = size(limit - held, index)
        if got is None:
            continue
        held += got[0]
        if got[0] > limit // (index + 1) and index:
            wrong.append(f"run {index} took {got[0]}, above its fair share")
    if held > limit:
        wrong.append(f"the reservations add to {held}, above {limit}")
    for cmd, environ, expected in (
        (["bash", "/t/tools/gate/deny.sh"], {}, "2"),
        (["bash", "scripts/test-image.sh", "x"], {}, "4"),
        (["bash", "deny.sh"], {"CHATKORD_RUN_GB": "3"}, "3"),
        (["bash", "scripts/gate/gate.sh"], {}, None),
        (["cargo", "deny.sh"], {}, None),
        (["bash"], {}, None),
    ):
        if script_cap(cmd, environ) != expected:
            wrong.append(f"script_cap({cmd}, {environ}) = {script_cap(cmd, environ)}, expected {expected}")
    for name, gb in LIGHT_SCRIPTS.items():
        try:
            run_cap(str(gb), limit)
        except ValueError:
            wrong.append(f"LIGHT_SCRIPTS {name} is no cap")
    with tempfile.TemporaryDirectory() as folder:
        # Two runs reserved 8 GiB each and use 1 each: a third is admitted beside them, as it was not when it counted
        # their reservations; and one of 2 GiB of a script that compiles nothing is admitted at once beside a raise.
        now = [1000.0]
        ledger = Ledger(Path(folder) / "f.ledger", Path(folder) / "f.lock", lambda pid, start: True,
                        use=lambda pid, start: GIB, clock=lambda: now[0])
        big = lambda free, others=0: (8 * GIB, 8 * GIB)
        for pid in (1, 2):
            ledger.admit(pid, str(pid), f"R{pid}", limit, big)
        three = lambda free, others=0: (9 * GIB, 9 * GIB) if free >= 9 * GIB else None
        if ledger.admit(3, "3", "young", limit, three) == (9 * GIB, 9 * GIB):
            wrong.append("real use: a run was admitted beside runs that had not shown their use")
        now[0] += RAMP_SECONDS + 1
        if ledger.admit(3, "3", "old", limit, three) != (9 * GIB, 9 * GIB):
            wrong.append("real use: a run waited beside runs that use 1 GiB of the 8 they reserved")
        # The machine's own memory bounds it too: with 4 GiB free less the margin, a run of 2 waits.
        low = Ledger(Path(folder) / "g.ledger", Path(folder) / "g.lock", lambda pid, start: True,
                     avail=lambda: SAFETY_MARGIN + GIB)
        two = lambda free, others=0: (2 * GIB, 2 * GIB) if free >= 2 * GIB else None
        if low.admit(5, "5", "low", limit, two) == (2 * GIB, 2 * GIB):
            wrong.append("real use: a run was admitted into memory the machine did not have free")
        if Ledger(Path(folder) / "h.ledger", Path(folder) / "h.lock", lambda pid, start: True,
                  avail=lambda: SAFETY_MARGIN + 3 * GIB).admit(6, "6", "ok", limit, two) != (2 * GIB, 2 * GIB):
            wrong.append("real use: a run waited with the memory free")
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
    entry = {"pid": 1, "start": "a", "command": "c", "floor": 0}
    for name, waiting, expected in (("an extra field", [{**entry, "later": 1}], True),
                                    ("a missing field", [{key: entry[key] for key in ("pid", "start", "command")}], False),
                                    ("a wrong type", [{**entry, "floor": "0"}], False)):
        if entries_valid({"waiting": waiting}, {"waiting": ENTRY_FIELDS["waiting"]}) != expected:
            wrong.append(f"ledger: entries_valid with {name} was not {expected}")
    ten = lambda free, others=0: (10 * GIB, 10 * GIB) if free >= 10 * GIB else None
    with tempfile.TemporaryDirectory() as folder:
        living = {(1, "a"), (2, "b"), (3, "c"), (4, "d")}
        ledger = Ledger(Path(folder) / "t.ledger", Path(folder) / "t.lock",
                        alive=lambda pid, start: (pid, start) in living)
        admit = lambda pid, start, name: ledger.admit(pid, start, name, 24 * GIB, ten, floor=10 * GIB)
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
        if ledger.admit(5, "e", "light", 24 * GIB, lambda free, others=0: (2 * GIB, 2 * GIB), light=True) != (2 * GIB, 2 * GIB):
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


def self_test_queue():
    """Checks that a run's own limit sizes only itself, and that a run behind another goes first only when that
    delays no run ahead of it."""
    wrong = []
    machine = int(31.2 * GIB)
    for override, expected in ((None, (23.4, 23.4)), ("11", (23.4, 11)), ("30", (30, 30)), ("5", (23.4, 5))):
        got = tuple(round(value / GIB, 1) for value in limits(machine, override))
        if got != expected:
            wrong.append(f"limits({override!r}) = {got}, expected {expected}")
    # The state seen at 10:28: four runs hold 10.8 GiB of a 23.4 GiB machine with 21 GiB available, and the first of
    # those waiting has its own limit of 11 GiB, below what the others hold with its own share added.
    now = [1000.0]
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "q.ledger", Path(folder) / "q.lock", lambda pid, start: True,
                        avail=lambda: 21 * GIB, clock=lambda: now[0])
        room, own = limits(machine, "11")
        for pid in range(1, 5):
            ledger.admit(pid, str(pid), f"held {pid}", room, lambda free, others=0: (int(2.7 * GIB), int(2.7 * GIB)))
        queue = (
            ("a run with its own 11 GB", sizer(own, 12, 2 * GIB)),
            ("nextest -p files", sizer(room, 12, GIB)),
            ("nextest -p sound --no-run", sizer(room, 12, GIB)),
            ("clippy -p share", sizer(room, 12, GIB)),
        )
        for index, (name, size) in enumerate(queue, start=5):
            got = ledger.admit(index, str(index), name, room, size, floor=size.floor)
            if isinstance(got, list):
                wrong.append(f"queue: {name!r} waited at 10:28 for {got}")
        if ledger.held_count() != 8:
            wrong.append(f"queue: {ledger.held_count()} of the 8 runs hold after the 10:28 queue")
    # The first run waits (its size says none) with a floor of 8 GiB, a second with 3, in a machine with 12 GiB free.
    none = lambda free, others=0: None
    two = lambda free, others=0: (2 * GIB, 2 * GIB) if free >= 2 * GIB else None
    five = lambda free, others=0: (5 * GIB, 5 * GIB) if free >= 5 * GIB else None
    with tempfile.TemporaryDirectory() as folder:
        ledger = Ledger(Path(folder) / "b.ledger", Path(folder) / "b.lock", lambda pid, start: True,
                        avail=lambda: SAFETY_MARGIN + 12 * GIB)
        admit = lambda pid, size, floor: ledger.admit(pid, str(pid), f"R{pid}", 24 * GIB, size, floor=floor)
        admit(1, none, 8 * GIB)
        if admit(2, two, 2 * GIB) != (2 * GIB, 2 * GIB):
            wrong.append("queue: a run that leaves the first one's floor free waited behind it")
        if isinstance(admit(3, five, 5 * GIB), list) is False:
            wrong.append("queue: a run that left the first one less than its floor was admitted before it")
        admit(4, none, 3 * GIB)
        if isinstance(admit(5, two, 2 * GIB), list) is False:
            wrong.append("queue: a run was admitted into the floor of the second run ahead of it")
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
