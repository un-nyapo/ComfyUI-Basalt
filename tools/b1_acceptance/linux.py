"""Linux observations and identity-checked signals for trial processes."""

import errno
import ipaddress
import os
import select
import signal
import socket
import time
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

PROC = Path("/proc")
LOOPBACK = "127.0.0.1"


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    pgid: int
    session: int
    start_ticks: int
    state: str
    uid: int | None
    executable: tuple[int, int] | None

    @property
    def generation(self):
        return self.pid, self.start_ticks

    @property
    def live(self):
        return self.state not in ("Z", "X")


def proc(pid):
    entry = PROC / str(pid)
    try:
        with (entry / "stat").open("rb") as stream:
            fields = stream.read().rsplit(b")", 1)[1].split()
        uid, executable = None, None
        try:
            uid = int(next(line for line in (entry / "status").read_bytes().splitlines()
                           if line.startswith(b"Uid:")).split()[2])
            info = (entry / "exe").stat()
            executable = info.st_dev, info.st_ino
        except (OSError, StopIteration):
            pass
        return Process(pid, int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]),
                       fields[0].decode("ascii"), uid, executable)
    except (OSError, IndexError, ValueError):
        return None


def processes():
    return [row for entry in PROC.iterdir() if entry.name.isdigit()
            if (row := proc(int(entry.name))) and row.live]


def argv(pid):
    try:
        with (PROC / str(pid) / "cmdline").open("rb") as stream:
            return [os.fsdecode(arg) for arg in stream.read(65536).split(b"\0") if arg]
    except OSError:
        return []


def related(basalt_root, comfy_root, rows):
    services = {"basalt": [], "comfyui": []}
    for row in rows:
        args = argv(row.pid)
        try:
            executable = (PROC / str(row.pid) / "exe").readlink()
            cwd = (PROC / str(row.pid) / "cwd").readlink()
        except OSError:
            executable, cwd = Path(), Path()
        if (executable.name == "basalt" or "serve.server" in args
                or any(Path(arg).name == "basalt" for arg in args[:2])
                or (cwd == basalt_root and "serve" in args)):
            services["basalt"].append(row)
        if any(arg == str(comfy_root / "main.py") or
               (Path(arg).name == "main.py" and "comfyui" in str(Path(arg).parent).lower())
               or (Path(arg).name == "main.py" and cwd == comfy_root) for arg in args[:5]):
            services["comfyui"].append(row)
    return services


def family(rows, roots):
    found = {root.pid for root in roots if same(root)}
    sessions = {root.session for root in roots if root.pid == root.session}
    size = -1
    while size != len(found):
        size = len(found)
        found.update(row.pid for row in rows if row.ppid in found or row.session in sessions)
    return [row for row in rows if row.pid in found]


def loopback_candidate(port=0):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((LOOPBACK, port))
        return probe.getsockname()[1]


def tcp():
    output = []
    for name in ("tcp", "tcp6"):
        try:
            with (PROC / "net" / name).open() as table:
                next(table)
                for line in table:
                    fields = line.split()
                    if fields[3] == "0A":
                        address, port = fields[1].split(":")
                        raw = bytes.fromhex(address)
                        if sys.byteorder == "little":
                            raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
                        output.append({"address": str(ipaddress.ip_address(raw)), "port": int(port, 16),
                                       "inode": int(fields[9])})
        except FileNotFoundError:
            if name == "tcp":
                raise
    return output


def unix(path):
    # Filter by full trial pathname. Do not retain other UNIX socket paths.
    with (PROC / "net/unix").open() as table:
        next(table)
        return [int(fields[6]) for line in table
                if len(fields := line.rstrip("\n").split(maxsplit=7)) == 8 and fields[7] == str(path)]


def sockets(row):
    try:
        result = set()
        for entry in (PROC / str(row.pid) / "fd").iterdir():
            try:
                target = os.readlink(entry)
            except FileNotFoundError:
                continue
            if target.startswith("socket:["):
                result.add(int(target[8:-1]))
        return result if same(row) else None
    except (OSError, ValueError):
        return None


def owned_listeners(rows, ports=(), *, all_owners=()):
    table = tcp()
    by_pid = {row.pid: sockets(row) for row in rows}
    wanted = {inode for owned in by_pid.values() if owned is not None for inode in owned}
    output = []
    for item in table:
        if item["port"] in ports or item["inode"] in wanted:
            owners = [pid for pid, inodes in by_pid.items() if inodes and item["inode"] in inodes]
            if not owners:
                owners = [row.pid for row in all_owners if row.pid not in by_pid
                          and item["inode"] in (sockets(row) or ())]
            output.append({**item, "owners": owners})
    return output


def same(identity, *, exact=False):
    current = proc(identity.pid)
    return bool(current and current.live and current.generation == identity.generation
                and current.session == identity.session and current.uid == identity.uid
                and (not exact or current.executable == identity.executable))


class Owned:
    """A pidfd pinned only after the caller establishes trial ownership."""

    def __init__(self, identity):
        if identity.uid != os.geteuid() or not same(identity):
            raise ProcessLookupError("trial identity unavailable")
        self.identity = identity
        self.fd = os.pidfd_open(identity.pid)
        if not same(identity):
            self.close()
            raise ProcessLookupError("trial identity changed")

    def exited(self):
        # A process pidfd becomes readable after the whole thread group exits.
        if self.fd is None:
            raise ValueError("trial process handle is closed")
        poller = select.poll()
        poller.register(self.fd, select.POLLIN)
        events = poller.poll(0)
        if any(flags & (select.POLLERR | select.POLLNVAL) for _, flags in events):
            raise ValueError("trial process handle could not be polled")
        return any(flags & (select.POLLIN | select.POLLHUP) for _, flags in events)

    def send(self, sig, *, exact=False):
        if self.fd is None or (exact and self.identity.executable is None) or not same(self.identity, exact=exact):
            return False
        try:
            signal.pidfd_send_signal(self.fd, sig)
        except OSError as error:
            if error.errno in (errno.ESRCH, errno.EPERM):
                return False
            raise
        return True

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def wait_for(predicate, timeout, interval=0.1):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def records(rows):
    # Equality checks use the effective UID, but evidence only needs its relation to our UID.
    return [{**{key: value for key, value in asdict(row).items() if key != "uid"},
             "same_euid": None if row.uid is None else row.uid == os.geteuid()} for row in rows]
