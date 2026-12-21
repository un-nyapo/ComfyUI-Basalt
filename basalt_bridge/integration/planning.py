"""Bounded native memory planning for the private Managed qualification path."""

import os
import re
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import strict_json
from ..types import BasaltError, ErrorCode
from .memory_observation import RAM
from .process import LaunchPlan, _file_identity, _process_stat, _session_active, _shipped_profiles
from .supervisor import check_pidfd, process_parent, ready

_OUTPUT_LIMIT = 65536
_UNSUPPORTED = ": this model's start sizes its memory as it allocates, with no dry run"
_PLAN_LIMITS = (
    "the dry run covers the models with routed experts",
    "the dry run covers one card",
    "the dry run covers one card and gpu-mode peer",
    "the dry run covers one card and gpu-mode split",
    "the KV pool needs virtual memory management, which this card does not offer",
)
_MODEL_UNAVAILABLE = re.compile(
    rb"--model: architecture is '[A-Za-z0-9_.-]+', (?:no model adapter is registered for it"
    rb"|a Basalt model this build left out) [(]"
)
_UNOBSERVED = ": its free memory cannot be read"
# The PID/session remains ours across exec. A closed gate cannot start the CLI.
_GATE = """
import ctypes, os, signal, sys
parent = int(sys.argv[1])
if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
    sys.exit(126)
if os.read(0, 1) != b"G":
    sys.exit(126)
os.execv(sys.argv[2], sys.argv[2:])
"""


class ProbeRecoveryError(BasaltError):
    def __init__(self):
        super().__init__(ErrorCode.STOP, "Native memory probe release could not be confirmed.")


def _invalid():
    return BasaltError(ErrorCode.RESPONSE, "Invalid native Basalt memory plan.")


def _count(value):
    if type(value) is not int or not 0 <= value <= (1 << 63) - 1:
        raise _invalid()
    return value


@dataclass(frozen=True)
class Command:
    argv: tuple
    environment: dict = field(repr=False)
    uuid: str
    smi: int
    kv: str
    context: int


def command_for(plan, uuid, smi):
    """Recreate the fixed server's single-GPU text engine arguments."""
    config = strict_json(plan.config_json.encode())
    entry, = config["models"]
    if (plan.vision != "off" or entry.get("vision") != "off"
            or config.get("server") != {"image-remote-only": True, "totals-file": "off"}
            or set(config) != {"version", "server", "models"} or config["version"] != 2
            or set(entry) - {"alias", "model", "gpu", "vision", "max-context", "kv", "ram-reserve-mib"}
            or type(entry.get("ram-reserve-mib")) is not int or entry["ram-reserve-mib"] <= 0
            or type(entry.get("max-context")) is not int or entry["max-context"] <= 0
            or not isinstance(entry.get("kv"), str) or not re.fullmatch(r"[a-z0-9]{1,16}", entry["kv"])
            or not re.fullmatch(r"gpu-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", uuid)
            or (str(plan.gpu) if plan.gpu is not None else None) != entry.get("gpu")):
        raise BasaltError(ErrorCode.UNSUPPORTED, "This Managed configuration has no qualified native probe arguments.")
    token = "GPU-" + uuid[4:]
    environment = dict(plan.environment, CUDA_VISIBLE_DEVICES=token, CUDA_DEVICE_ORDER="PCI_BUS_ID")
    return Command((str(plan.executable), "--serve", "--model", entry["model"], "--gpu", "0",
                    "--ram-reserve-mib", str(entry["ram-reserve-mib"]), "--max-context",
                    str(entry["max-context"]), "--kv", entry["kv"], "--gpu-plan"),
                   environment, token, smi, entry["kv"], entry["max-context"])


def profile_identity(plan):
    """Native planners can read shipped defaults beyond the .basalt pack."""
    if plan.executable.is_symlink():
        raise BasaltError(ErrorCode.CONFLICT, "Cannot verify the native probe installation root.")
    entry, = strict_json(plan.config_json.encode())["models"]
    executable = _file_identity(plan.executable, "bin/basalt", execute=True)
    model = _file_identity(Path(entry["model"]), "the Basalt model")
    if executable != plan.files[0] or model != plan.files[2]:
        raise BasaltError(ErrorCode.CONFLICT, "The Basalt binary or model changed after launch preparation.")
    return _shipped_profiles(plan.root)


@dataclass(frozen=True)
class Estimate:
    vram: int
    ram: int
    cuda_free: int


def decode_result(raw):
    return strict_json(raw.strip().splitlines()[-1])


def plan_unsupported(arch, reason):
    if not isinstance(arch, str) or not re.fullmatch(r"[a-z0-9_]{1,24}", arch) or not isinstance(reason, str):
        return False
    return reason == arch + _UNSUPPORTED or reason in tuple(f"{arch}: {limit}" for limit in _PLAN_LIMITS)


def parse_result(raw, returncode, command, stderr=b""):
    if returncode and _MODEL_UNAVAILABLE.search(stderr):
        raise BasaltError(ErrorCode.MODEL_UNSUPPORTED, "This Basalt binary cannot load the model architecture.")
    try:
        result = decode_result(raw)
        error = result["error"]
        if not isinstance(error, str):
            raise _invalid()
        if error or returncode:
            raise BasaltError(ErrorCode.EXITED, "Native Basalt memory planner failed.")
        card, = result["cards"]
        if (result["devices"] != command.uuid or result["mode"] != "" or card["token"] != command.uuid
                or _count(card["smi"]) != command.smi or _count(card["visible"]) != 0):
            raise BasaltError(ErrorCode.OWNERSHIP, "Native plan device does not match the bound physical UUID.")
        memory = result["memory"]
        if memory is None:
            reason = result["memory_reason"]
            arch = result["arch"]
            if plan_unsupported(arch, reason):
                return None
            if isinstance(reason, str) and reason.endswith(_UNOBSERVED):
                raise BasaltError(ErrorCode.OBSERVATION, "Native CUDA free memory could not be measured.")
            raise _invalid()
        if memory["kv"] != command.kv or _count(memory["context"]) != command.context:
            raise BasaltError(ErrorCode.CONFLICT, "Native plan differs from the effective context or KV.")
        if memory["verdict"] == "no" and isinstance(memory["why"], str) and memory["why"]:
            raise BasaltError(ErrorCode.CAPACITY, "Native planner could not fit the requested configuration.")
        if memory["verdict"] not in ("fits", "ram") or memory["why"] != "":
            raise _invalid()
        usage, = memory["cards"]
        if (_count(usage["device"]) != 0 or _count(usage["visible"]) != 0
                or usage["role"] != "main" or _count(usage["reclaimed"]) != 0):
            raise _invalid()
        used = _count(usage["used"])
        if used == 0 or used != sum(_count(size) for size in (
                usage["weights"], usage["kv"]["bytes"], usage["workspace"], usage["runtime"],
                usage["vision"], usage["experts"]["bytes"])) or usage["vision"] != 0:
            raise _invalid()
        required = used + _count(usage["reserve"])
        available, total = _count(usage["free"]), _count(usage["total"])
        if available > total or required > available:
            raise BasaltError(ErrorCode.VRAM, "Native plan exceeds measured CUDA free memory.")
        host = memory["host"]
        host_total = _count(host["total"])
        if host_total != sum(_count(host[key]) for key in ("expert_bytes", "ple", "pinned")):
            raise _invalid()
        _count(host["available"])
        return Estimate(required, host_total, available)
    except (IndexError, KeyError, TypeError, ValueError, RecursionError):
        raise _invalid() from None


def run_probe(plan, command, deadline, check, observe, released, *,
              inspect_child=lambda pid: None, on_output=None, poll_interval=0.05):
    """Run a single native CLI child and always check ownership and release."""
    def boundary():
        check()
        if time.monotonic() >= deadline:
            raise BasaltError(ErrorCode.DEADLINE, "Native memory probe exceeded the shared admission deadline.")

    boundary()
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _GATE, str(os.getpid()), *command.argv],
            env=command.environment, cwd=plan.root, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise BasaltError(ErrorCode.LAUNCH, "Cannot start the native memory probe.") from None
    fd = None
    started = None
    output, errors = bytearray(), bytearray()
    try:
        try:
            fd = os.pidfd_open(child.pid)
            check_pidfd(fd, child.pid)
            _, session, started = _process_stat(Path(f"/proc/{child.pid}"))
            if session != child.pid or process_parent(child.pid) != os.getpid():
                raise BasaltError(ErrorCode.OWNERSHIP, "Cannot identify the gated native memory probe.")
            inspect_child(child.pid)
        except (ValueError, RuntimeError, OSError, IndexError):
            raise BasaltError(ErrorCode.OWNERSHIP, "Cannot verify native memory probe ownership.") from None
        boundary()
        child.stdin.write(b"G")
        child.stdin.close()
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ, output)
            selector.register(child.stderr, selectors.EVENT_READ, errors)
            while selector.get_map():
                boundary()
                if not ready(fd):
                    observe(child.pid)
                for event, _ in selector.select(min(poll_interval, max(0, deadline - time.monotonic()))):
                    block = os.read(event.fd, 4096)
                    if not block:
                        selector.unregister(event.fileobj)
                        continue
                    event.data.extend(block)
                    if len(event.data) > _OUTPUT_LIMIT:
                        raise _invalid()
            while not ready(fd):
                boundary()
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        if on_output is not None:
            on_output(bytes(output), child.wait())
    except OSError:
        raise BasaltError(ErrorCode.RESPONSE, "Native memory probe output could not be read.") from None
    finally:
        try:
            child.stdin.close()
            if fd is not None and not ready(fd):
                # Clean up after cancellation/timeout even when the admission deadline has passed.
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child.wait(timeout=2)
            if started is not None and (_session_active(child.pid) or not released(child.pid, started)):
                raise ProbeRecoveryError()
        except (BasaltError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise ProbeRecoveryError() from error
        finally:
            child.stdout.close()
            child.stderr.close()
            if fd is not None:
                os.close(fd)
    boundary()
    return parse_result(output, child.returncode, command, errors)


@dataclass(frozen=True)
class Qualification:
    """Process-private evidence for one exact launch and measurement scope."""

    plan: LaunchPlan
    epoch: tuple
    limits: tuple
    profiles: tuple
    probe_ram: int
    probe_vram: int
    load_ram: int
    load_vram: int
    extra_ram: int = 0
    extra_vram: int = 0
    ram_drift: int = 0
    vram_growth: int = 0

    def __post_init__(self):
        values = (self.probe_ram, self.probe_vram, self.load_ram, self.load_vram,
                  self.extra_ram, self.extra_vram, self.ram_drift, self.vram_growth)
        if any(type(value) is not int or value < 0 for value in values) or min(values[:4]) <= 0:
            raise ValueError("Qualification requires positive measured process and load bounds.")


@dataclass(frozen=True)
class PlanBudget:
    estimate: Estimate
    qualification: Qualification
    after: RAM
    free: int
    total: int

    def verify(self, ram, gpu):
        if (ram.changed_pressure(self.after)
                or abs(ram.available - self.after.available) > self.qualification.ram_drift):
            raise BasaltError(ErrorCode.RAM, "Native plan RAM observations have expired. Start a new admission.")
        if (gpu.total != self.total or gpu.free < max(self.free, self.estimate.cuda_free)
                or gpu.free > self.free + self.qualification.vram_growth):
            raise BasaltError(ErrorCode.VRAM, "Native plan GPU observations have expired. Start a new admission.")

    @property
    def ram(self):
        return max(self.qualification.load_ram, self.estimate.ram + self.qualification.extra_ram)

    @property
    def vram(self):
        return max(self.qualification.load_vram, self.estimate.vram + self.qualification.extra_vram)
