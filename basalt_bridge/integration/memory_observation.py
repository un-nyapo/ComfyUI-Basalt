"""Byte-precision Linux and NVIDIA observations used at memory admission boundaries."""

import ctypes as C
import os
import re
import subprocess
import sys
import time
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
    limits: tuple = ()

    def changed_pressure(self, previous, *, new_child=False):
        if self.pressured:
            return True
        if new_child:
            return (not set(previous.limits) <= set(self.limits)
                    or not set(previous.events) <= set(self.events))
        return self.limits != previous.limits or self.events != previous.events

def _number(path):
    value = int(path.read_text(encoding="ascii"))
    if value < 0:
        raise ValueError
    return value


def _words(path):
    return dict(line.split() for line in path.read_text(encoding="ascii").splitlines())


def _unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


# Linux nsfs reserves this inode for init_cgroup_ns (linux/nsfs.h and proc_ns.h).
_INITIAL_CGROUP_NS = "cgroup:[4026531835]"


def _memory_groups(proc, leader):
    if os.readlink(proc / "self/ns/cgroup") != _INITIAL_CGROUP_NS:
        raise ValueError("cgroup namespace hides the host hierarchy")
    mounts = []
    for line in (proc / "self/mountinfo").read_text(encoding="ascii").splitlines():
        left, right = line.split(" - ", 1)
        system, _, options = right.split()
        if system == "cgroup2" or (system == "cgroup" and "memory" in options.split(",")):
            root, point = map(_unescape, left.split()[3:5])
            mounts.append((system == "cgroup2", Path(root), Path(point), left.split()[2]))

    groups = set()
    members = ("self",) if leader is None else ("self", str(leader))
    for member in members:
        rows = [line.split(":", 2) for line in (proc / member / "cgroup").read_text(encoding="ascii").splitlines()]
        memory = [(False, loc) for _, names, loc in rows if "memory" in names.split(",")]
        unified = [(True, loc) for _, names, loc in rows if not names]
        if len(memory or unified) > 1:
            raise ValueError("ambiguous memory hierarchy")
        if not (memory or unified):
            controllers = dict((name, enabled) for name, _, _, enabled in
                               (line.split() for line in (proc / "cgroups").read_text().splitlines()
                                if line and not line.startswith("#")))
            if controllers.get("memory", "0") != "0":
                raise ValueError("enabled memory controller has no visible membership")
        for v2, loc in memory or unified:
            path = Path(loc)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError
            # A subtree mount alone cannot reveal enclosing hard limits.
            roots = [(point, device) for version, root, point, device in mounts
                     if version == v2 and root == Path("/")]
            if not roots or len({device for _, device in roots}) != 1:
                raise ValueError
            root, device = roots[0]
            for relative in (path, *path.parents):
                groups.add((v2, root / relative.relative_to("/"), relative == Path("/"), device))
    return sorted(groups)


def read_ram(leader=None, proc=Path("/proc")):
    try:
        with (proc / "meminfo").open(encoding="ascii") as stream:
            available = next(int(line.split()[1]) * 1024 for line in stream if line.startswith("MemAvailable:"))
        if available < 0:
            raise ValueError
        charges, events, limits = [], [], []
        pressured = False
        groups = _memory_groups(proc, leader)
        for v2, group, root, device in groups:
            identity = (v2, device, group, group.stat().st_ino)
            limit_name, usage_name = ("memory.max", "memory.current") if v2 else (
                "memory.limit_in_bytes", "memory.usage_in_bytes")
            try:
                limit = (group / limit_name).read_text(encoding="ascii").strip()
            except FileNotFoundError:
                if not v2 or (group / usage_name).exists():
                    raise
                # A unified root or an undelegated subgroup can lack its own controller.
                # Reading cgroup.controllers distinguishes it from a vanished path.
                available_controllers = (group / "cgroup.controllers").read_text(encoding="ascii").split()
                if not root:
                    enabled = (group.parent / "cgroup.subtree_control").read_text(encoding="ascii").split()
                    if "memory" in enabled or "memory" in available_controllers:
                        raise ValueError
                limits.append((identity, None, None))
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
            high = None
            if v2:
                ceiling = (group / "memory.high").read_text(encoding="ascii").strip()
                if ceiling != "max":
                    high = int(ceiling)
                    if high < 0:
                        raise ValueError
                    pressured |= usage >= high
                    available = min(available, max(0, high - usage))
                counters = _words(group / "memory.events")
                events.extend(((group, key), int(counters[key])) for key in ("high", "max", "oom", "oom_kill"))
            else:
                pressured |= _words(group / "memory.oom_control")["under_oom"] != "0"
                events.append(((group, "failcnt"), _number(group / "memory.failcnt")))
            limits.append((identity, limit, high))
        if groups != _memory_groups(proc, leader) or any(value < 0 for _, value in events):
            raise ValueError
        return RAM(available, tuple(charges), tuple(events), pressured, tuple(limits))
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


class NVMLObservationError(BasaltError):
    """Fixed diagnostic fields safe to include in an evidence record."""

    def __init__(self, reason, *, api=None, status=None, counts=None):
        super().__init__(ErrorCode.VRAM, f"Cannot verify Managed GPU observation ({reason}).")
        self.reason = reason
        self.api = api
        self.status = status
        self.counts = counts


def _process_chargeable(memory):
    total, free, used, reserved = (memory.total, memory.free, memory.used, memory.reserved)
    occupied = total - free
    chargeable = occupied - reserved
    # NVML documents used inclusive of reserve. Some drivers report it separately.
    if total <= 0 or not 0 <= free <= total or not 0 <= reserved <= occupied or used not in (occupied, chargeable):
        raise NVMLObservationError("memory_accounting", api="nvmlDeviceGetMemoryInfo_v2",
                                   counts={"total": total, "free": free, "used": used, "reserved": reserved})
    return chargeable


class NVIDIA:
    """NVML reports byte counts. Missing compute or graphics data is an error."""

    def __init__(self):
        try:
            self.lib = C.CDLL("libnvidia-ml.so.1")
        except OSError:
            raise NVMLObservationError("api_failure", api="libnvidia-ml.so.1") from None

    def call(self, name, *args):
        try:
            return getattr(self.lib, name)(*args)
        except AttributeError:
            raise NVMLObservationError("api_failure", api=name) from None

    def _checked(self, name, *args):
        status = self.call(name, *args)
        if status != 0:
            raise NVMLObservationError("api_failure", api=name, status=status)

    def compute_ordinals(self):
        """Use the same ordered compute inventory as the fixed native launcher."""
        self._checked("nvmlInit_v2")
        try:
            count = C.c_uint()
            self._checked("nvmlDeviceGetCount_v2", C.byref(count))
            if not 0 < count.value <= 65536:
                raise NVMLObservationError("gpu_inventory")
            cards = []
            for index in range(count.value):
                handle, major, minor = C.c_void_p(), C.c_int(), C.c_int()
                self._checked("nvmlDeviceGetHandleByIndex_v2", index, C.byref(handle))
                capability = self.call("nvmlDeviceGetCudaComputeCapability", handle, C.byref(major), C.byref(minor))
                if capability == 3:  # Native selection skips NVML_ERROR_NOT_SUPPORTED devices.
                    continue
                identifier = C.create_string_buffer(96)
                if capability != 0:
                    raise NVMLObservationError("api_failure", api="nvmlDeviceGetCudaComputeCapability", status=capability)
                self._checked("nvmlDeviceGetUUID", handle, identifier, len(identifier))
                cards.append((index, identifier.value.decode("ascii").lower()))
            return tuple(cards)
        except (UnicodeError, ValueError):
            raise NVMLObservationError("gpu_inventory") from None
        finally:
            self.call("nvmlShutdown")

    def _rows(self, handle, kind):
        name = f"nvmlDeviceGet{kind}RunningProcesses_v3"
        count = C.c_uint()
        code = self.call(name, handle, C.byref(count), None)
        if code == 0 and count.value == 0:
            return {}
        for _ in range(3):
            if code != 7 or not 0 < count.value <= 65536:  # NVML_ERROR_INSUFFICIENT_SIZE
                raise NVMLObservationError("process_observation", api=name, status=code)
            data = (_Process * count.value)()
            code = self.call(name, handle, C.byref(count), data)
            if code == 0:
                if count.value > len(data):
                    raise NVMLObservationError("process_observation", api=name, status=code)
                rows = {}
                for row in data[:count.value]:
                    if row.used == (1 << 64) - 1 or row.pid in rows:
                        raise NVMLObservationError("process_observation", api=name, status=code)
                    rows[row.pid] = row.used
                return rows
        raise NVMLObservationError("process_observation", api=name, status=code)

    def _read_rows(self, handle):
        compute = self._rows(handle, "Compute")
        graphics = self._rows(handle, "Graphics")
        rows = []
        for pid in sorted(compute.keys() | graphics.keys()):
            if pid in compute and pid in graphics and compute[pid] != graphics[pid]:
                raise NVMLObservationError("process_observation")
            try:
                _, _, started = _process_stat(Path(f"/proc/{pid}"))
            except (OSError, ValueError, IndexError):
                raise NVMLObservationError("process_observation") from None
            rows.append(GPURow(pid, started, compute.get(pid, graphics.get(pid)), pid in compute, pid in graphics))
        return tuple(rows)

    def snapshot(self, uuid):
        self._checked("nvmlInit_v2")
        try:
            handle = C.c_void_p()
            identifier = ("GPU-" + uuid.removeprefix("gpu-")).encode("ascii")
            self._checked("nvmlDeviceGetHandleByUUID", C.c_char_p(identifier), C.byref(handle))
            current, pending = C.c_uint(), C.c_uint()
            api = "nvmlDeviceGetMigMode"
            mig_mode = self.call(api, handle, C.byref(current), C.byref(pending))
            if mig_mode not in (0, 3):
                raise NVMLObservationError("api_failure", api=api, status=mig_mode)
            if current.value or pending.value:
                raise NVMLObservationError("mig_enabled", api=api)
            memory = _Memory()
            memory.version = C.sizeof(_Memory) | (2 << 24)
            actual = C.create_string_buffer(96)
            for _ in range(3):
                rows = self._read_rows(handle)
                self._checked("nvmlDeviceGetMemoryInfo_v2", handle, C.byref(memory))
                self._checked("nvmlDeviceGetUUID", handle, actual, len(actual))
                if actual.value.lower() != identifier.lower():
                    raise NVMLObservationError("uuid_mismatch", api="nvmlDeviceGetUUID")
                used = _process_chargeable(memory)
                if rows == self._read_rows(handle):
                    return GPUUsage(memory.total, memory.free, used, rows)
            raise NVMLObservationError("process_observation")
        except (OSError, ValueError, IndexError):
            raise _gpu_unknown() from None
        finally:
            self.call("nvmlShutdown")


# Only enumerate devices in a fresh CUDA process. No context or CUDA allocation
# is made, and the current Torch allocator is untouched.
_CUDA_UUID_PROBE = """\
import ctypes as C
from uuid import UUID
import sys
lib = C.CDLL('libcuda.so.1')
count, device = C.c_int(), C.c_int()
raw = (C.c_ubyte * 16)()
if (lib.cuInit(0) or lib.cuDeviceGetCount(C.byref(count)) or count.value != 1
        or lib.cuDeviceGet(C.byref(device), 0) or lib.cuDeviceGetUuid_v2(C.byref(raw), device)):
    raise SystemExit(1)
if len(sys.argv) > 1:
    integrated = C.c_int()
    # CU_DEVICE_ATTRIBUTE_INTEGRATED, queried without creating a context.
    if lib.cuDeviceGetAttribute(C.byref(integrated), 18, device) or integrated.value != 0:
        raise SystemExit(1)
print('gpu-' + str(UUID(bytes=bytes(raw))))
"""


def cuda_bound_uuid(environment, deadline, *, discrete=False):
    timeout = min(2, deadline - time.monotonic())
    if timeout <= 0:
        raise BasaltError(ErrorCode.DEADLINE, "Managed CUDA device observation exceeded its deadline.")
    command = [sys.executable, "-I", "-S", "-c", _CUDA_UUID_PROBE]
    if discrete:
        command.append("discrete")
    try:
        result = subprocess.run(command, timeout=timeout, env=environment, check=True, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return result.stdout.strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise _gpu_unknown() from None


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
