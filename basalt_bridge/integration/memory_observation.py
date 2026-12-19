"""Byte-precision Linux and NVIDIA observations used at memory admission boundaries."""

import ctypes as C
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ..types import BasaltError, ErrorCode
from .process import _process_stat, _socket_inodes


@dataclass(frozen=True)
class RAM:
    available: int
    charges: tuple
    events: tuple
    pressured: bool

    def changed_pressure(self, previous):
        return (self.pressured or self.charges_keys != previous.charges_keys or self.events != previous.events)

    @property
    def charges_keys(self):
        return tuple(group for group, _ in self.charges)


def _number(path):
    value = int(path.read_text(encoding="ascii"))
    if value < 0:
        raise ValueError
    return value


def _words(path):
    return dict(line.split() for line in path.read_text(encoding="ascii").splitlines())


def _unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _memory_groups(proc, leader):
    mounts = []
    for line in (proc / "self/mountinfo").read_text(encoding="ascii").splitlines():
        left, right = line.split(" - ", 1)
        system, _, options = right.split()
        if system == "cgroup2" or (system == "cgroup" and "memory" in options.split(",")):
            root, point = map(_unescape, left.split()[3:5])
            mounts.append((system == "cgroup2", Path(root), Path(point)))

    groups = set()
    members = ("self",) if leader is None else ("self", str(leader))
    for member in members:
        rows = [line.split(":", 2) for line in (proc / member / "cgroup").read_text(encoding="ascii").splitlines()]
        memory = [(False, loc) for _, names, loc in rows if "memory" in names.split(",")]
        unified = [(True, loc) for _, names, loc in rows if not names]
        for v2, loc in memory or unified:
            path = Path(loc)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError
            # A subtree mount alone cannot reveal enclosing hard limits.
            roots = [point for version, root, point in mounts if version == v2 and root == Path("/")]
            if not roots:
                raise ValueError
            root = roots[0]
            for relative in (path, *path.parents):
                groups.add((v2, root / relative.relative_to("/"), relative == Path("/")))
    return sorted(groups)


def read_ram(leader=None, proc=Path("/proc")):
    try:
        with (proc / "meminfo").open(encoding="ascii") as stream:
            available = next(int(line.split()[1]) * 1024 for line in stream if line.startswith("MemAvailable:"))
        if available < 0:
            raise ValueError
        charges, events = [], []
        pressured = False
        for v2, group, root in _memory_groups(proc, leader):
            limit_name, usage_name = ("memory.max", "memory.current") if v2 else (
                "memory.limit_in_bytes", "memory.usage_in_bytes")
            try:
                limit = (group / limit_name).read_text(encoding="ascii").strip()
            except FileNotFoundError:
                if not v2 or (group / usage_name).exists():
                    raise
                # A unified root or an undelegated subgroup can lack its own controller.
                # Reading cgroup.controllers distinguishes it from a vanished path.
                if "memory" in (group / "cgroup.controllers").read_text(encoding="ascii").split() and not root:
                    raise ValueError
                continue
            usage = _number(group / usage_name)
            charges.append((group, usage))
            if limit != "max":
                maximum = int(limit)
                if maximum < 0:
                    raise ValueError
                # Linux v1 represents unlimited memory by a page-aligned LONG_MAX.
                if v2 or maximum < (1 << 63) - os.sysconf("SC_PAGE_SIZE"):
                    available = min(available, max(0, maximum - usage))
            if v2:
                high = (group / "memory.high").read_text(encoding="ascii").strip()
                if high != "max":
                    pressured |= usage >= int(high)
                counters = _words(group / "memory.events")
                events.extend(((group, key), int(counters[key])) for key in ("high", "max", "oom", "oom_kill"))
            else:
                pressured |= _words(group / "memory.oom_control")["under_oom"] != "0"
                events.append(((group, "failcnt"), _number(group / "memory.failcnt")))
        if any(value < 0 for _, value in events):
            raise ValueError
        return RAM(available, tuple(charges), tuple(events), pressured)
    except (OSError, ValueError, IndexError, KeyError, StopIteration):
        raise BasaltError(ErrorCode.RAM, "Cannot verify Managed RAM or cgroup limits.") from None


@dataclass(frozen=True)
class GPURow:
    pid: int
    started: int
    used: int
    compute: bool
    graphics: bool


@dataclass(frozen=True)
class GPUUsage:
    total: int
    free: int
    used: int
    rows: tuple[GPURow, ...]


class _Memory(C.Structure):
    _fields_ = [("version", C.c_uint), ("total", C.c_ulonglong), ("reserved", C.c_ulonglong),
                ("free", C.c_ulonglong), ("used", C.c_ulonglong)]


class _Process(C.Structure):
    _fields_ = [("pid", C.c_uint), ("used", C.c_ulonglong), ("instance", C.c_uint), ("compute", C.c_uint)]


def _gpu_unknown():
    return BasaltError(ErrorCode.VRAM, "Cannot verify Managed GPU memory, context attribution, or physical UUID.")


class NVIDIA:
    """NVML reports byte counts. Missing compute or graphics data is an error."""

    def __init__(self):
        try:
            self.lib = C.CDLL("libnvidia-ml.so.1")
        except OSError:
            raise _gpu_unknown() from None

    def call(self, name, *args):
        try:
            return getattr(self.lib, name)(*args)
        except AttributeError:
            raise _gpu_unknown() from None

    def _rows(self, handle, kind):
        name = f"nvmlDeviceGet{kind}RunningProcesses_v3"
        count = C.c_uint()
        code = self.call(name, handle, C.byref(count), None)
        if code == 0 and count.value == 0:
            return {}
        for _ in range(3):
            if code != 7 or not 0 < count.value <= 65536:  # NVML_ERROR_INSUFFICIENT_SIZE
                raise _gpu_unknown()
            data = (_Process * count.value)()
            code = self.call(name, handle, C.byref(count), data)
            if code == 0:
                if count.value > len(data):
                    raise _gpu_unknown()
                rows = {}
                for row in data[:count.value]:
                    if row.used == (1 << 64) - 1 or row.pid in rows:
                        raise _gpu_unknown()
                    rows[row.pid] = row.used
                return rows
        raise _gpu_unknown()

    def _read_rows(self, handle):
        compute = self._rows(handle, "Compute")
        graphics = self._rows(handle, "Graphics")
        rows = []
        for pid in sorted(compute.keys() | graphics.keys()):
            if pid in compute and pid in graphics and compute[pid] != graphics[pid]:
                raise _gpu_unknown()
            _, _, started = _process_stat(Path(f"/proc/{pid}"))
            rows.append(GPURow(pid, started, compute.get(pid, graphics.get(pid)), pid in compute, pid in graphics))
        return tuple(rows)

    def snapshot(self, uuid):
        if self.call("nvmlInit_v2") != 0:
            raise _gpu_unknown()
        try:
            handle = C.c_void_p()
            identifier = ("GPU-" + uuid.removeprefix("gpu-")).encode("ascii")
            if self.call("nvmlDeviceGetHandleByUUID", C.c_char_p(identifier), C.byref(handle)) != 0:
                raise _gpu_unknown()
            current, pending = C.c_uint(), C.c_uint()
            mig_mode = self.call("nvmlDeviceGetMigMode", handle, C.byref(current), C.byref(pending))
            if mig_mode not in (0, 3) or current.value or pending.value:
                raise _gpu_unknown()
            memory = _Memory()
            memory.version = C.sizeof(_Memory) | (2 << 24)
            rows = self._read_rows(handle)
            if self.call("nvmlDeviceGetMemoryInfo_v2", handle, C.byref(memory)) != 0:
                raise _gpu_unknown()
            actual = C.create_string_buffer(96)
            if (self.call("nvmlDeviceGetUUID", handle, actual, len(actual)) != 0
                    or actual.value.lower() != identifier.lower() or rows != self._read_rows(handle)
                    or not 0 <= memory.free <= memory.total
                    or memory.total - memory.free != memory.used):
                raise _gpu_unknown()
            # NVML v2 includes reserved in used. Normalize to process-chargeable usage.
            used = memory.total - memory.free - memory.reserved
            if used < 0:
                raise _gpu_unknown()
            return GPUUsage(memory.total, memory.free, used, rows)
        except (OSError, ValueError, IndexError):
            raise _gpu_unknown() from None
        finally:
            self.call("nvmlShutdown")


_DISPLAY = {"Xorg", "Xwayland", "gnome-shell", "kwin_wayland", "sway", "weston"}


def display_process(row):
    if row.compute or not row.graphics:
        return False
    try:
        process = Path(f"/proc/{row.pid}")
        executable = (process / "exe").resolve(strict=True)
        stat = executable.stat()
        if (executable.name not in _DISPLAY or stat.st_uid != 0 or stat.st_mode & 0o022
                or not any(executable.is_relative_to(prefix) for prefix in ("/usr/bin", "/usr/lib", "/usr/libexec"))):
            return False
        sockets = _socket_inodes(process)
        with Path("/proc/net/unix").open(encoding="ascii") as stream:
            next(stream)
            for line in stream:
                fields = line.split()
                if (len(fields) == 8 and fields[3] == "00010000" and fields[6] in sockets
                        and re.fullmatch(r"@?/tmp/\.X11-unix/X\d+|/run/user/\d+/wayland-\d+", fields[7])):
                    return _process_stat(process)[2] == row.started
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return False
