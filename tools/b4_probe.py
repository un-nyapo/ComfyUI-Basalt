"""Opt-in Gentoo evidence collection for R01B."""

import argparse
import json
import os
import re
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

from basalt_bridge.config import ServerConfig, read_settings, strict_json
from basalt_bridge.integration.memory import ManagedMemory, _gpus, _physical_gpu, _pid_start
from basalt_bridge.integration.memory_observation import NVIDIA, NVMLObservationError, read_ram
from basalt_bridge.integration.models import KV_FORMATS
from basalt_bridge.integration.planning import ProbeRecoveryError, command_for, profile_identity, run_probe
from basalt_bridge.integration.process import ProcessManager
from basalt_bridge.types import BasaltError, ErrorCode, ModelSpec
from tools.b1_acceptance import evidence
from tools.b4_plan_evidence import details

_GIB = 1 << 30
_BRIDGE = Path(__file__).resolve().parents[1]
_UPSTREAM = {
    "7bfd9828d1e3884098b591988b09e1d44c4429a0": b"v0.7.3",
    "bb70ebecd4fa0a0413aceaa42922f36b3fe810b7": b"v0.8.0",
}
_UUID = re.compile(r"gpu-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class TrialStop(BasaltError):
    def __init__(self, outcome, code, reason):
        super().__init__(code, reason)
        self.outcome = outcome


class Capture:
    def __init__(self, log):
        self.log = log
        self.sequence = 0
        self.groups = {}
        self.phases = set()
        self.recovery = "not_applicable"
        self.last_during = None
        self.output = False
        self.expected_phases = {"before", "during", "after"}

    def record(self, event, **values):
        self.sequence += 1
        print(json.dumps({"event": event, "seq": self.sequence, "monotonic_ns": time.monotonic_ns(), **values}),
              file=self.log, flush=True)

    def nvml_error(self, error, phase):
        self.record("nvml_error", phase=phase, reason=error.reason, api=error.api,
                    status=error.status, counts=error.counts)

    def sample(self, sensor, uuid, phase, pid=None):
        started = time.monotonic_ns()
        try:
            ram = read_ram(pid)
            ram_at = time.monotonic_ns()
            gpu = sensor.snapshot(uuid)
        except NVMLObservationError as error:
            self.nvml_error(error, phase)
            self.stop("observation_unavailable", ErrorCode.OBSERVATION, error.reason)
        except (BasaltError, OSError, ValueError, RuntimeError) as error:
            if (phase == "during" and isinstance(error, BasaltError) and error.code is ErrorCode.RAM
                    and not Path(f"/proc/{pid}/exe").exists()):
                return None  # The process exited before its RAM observation could finish.
            self.stop("observation_unavailable", ErrorCode.OBSERVATION, phase)

        def group(path):
            return self.groups.setdefault(path, len(self.groups) + 1)

        if (phase == "during" and not any(row.pid == pid for row in gpu.rows)
                and not Path(f"/proc/{pid}/exe").exists()):
            phase = "exit_edge"
        self.record("sample", phase=phase, pid=pid, started_ns=started,
                    ram_observed_ns=ram_at, nvml_observed_ns=time.monotonic_ns(),
                    ram_bytes=ram.available, pressure=ram.pressured,
                    charges=[(group(path), charge) for path, charge in ram.charges],
                    limits=[(group(identity[2]), 2 if identity[0] else 1, hard, high)
                            for identity, hard, high in ram.limits],
                    events=[(group(path), key, counter) for (path, key), counter in ram.events],
                    gpu_free_bytes=gpu.free, gpu_total_bytes=gpu.total,
                    gpu_rows=[asdict(row) for row in gpu.rows])
        self.phases.add(phase)
        if phase == "during":
            self.last_during = self.sequence
        return ram, gpu

    def stop(self, outcome, code, reason):
        self.record("condition", outcome=outcome, code=code, reason=reason)
        raise TrialStop(outcome, code, reason)

    def finish(self, outcome, *, code=None, reason=None, plan_status=None):
        missing = sorted(self.expected_phases - self.phases)
        if not self.output:
            missing.append("native_plan")
        if self.recovery != "confirmed":
            missing.append("gpu_release")
        if outcome == "complete" and missing:
            outcome, reason = "incomplete", "missing_evidence"
        status = 0 if outcome == "complete" else 3 if outcome == "incomplete" else 2
        self.record("end", outcome=outcome, exit_code=status, code=code, reason=reason,
                    plan_status=plan_status, phases=sorted(self.phases), missing=missing, recovery=self.recovery)
        return status


def _revision(directory):
    sha = evidence.sha(directory)
    dirty = evidence.command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=directory)
    if sha is None or dirty != "":
        raise TrialStop("failed", ErrorCode.CONFIG, "checkout_unavailable_or_dirty")
    return sha


def _artifact(path, identity):
    device, inode, size, mtime, ctime = identity
    return {"sha256": evidence.fingerprint(path), "device": device, "inode": inode, "size_bytes": size,
            "mtime_ns": mtime, "ctime_ns": ctime}


def _minimum(ram, gpu, ram_min, gpu_min):
    if ram.pressured or ram.available < ram_min * _GIB:
        raise TrialStop("safety_stop", ErrorCode.RAM, "ram_floor_or_pressure")
    if gpu.free < gpu_min * _GIB:
        raise TrialStop("safety_stop", ErrorCode.VRAM, "vram_floor")


def _elapsed(capture, deadline):
    if time.monotonic() >= deadline:
        capture.stop("incomplete", ErrorCode.DEADLINE, "collection_timeout")


def _configuration(args, card):
    config = ServerConfig(basalt_root=str(args.root), basalt_python=str(args.python))
    spec = ModelSpec("r01b-evidence", str(args.model), gpu=0, max_context=args.context, kv=args.kv, vision="off")
    plan = ProcessManager(config).prepare(spec)
    profiles = profile_identity(plan)
    entry, = strict_json(plan.config_json.encode())["models"]
    configuration = dict(context=args.context, kv=args.kv, gpu=0, vision="off", serve=True,
                         ram_reserve_mib=entry["ram-reserve-mib"], cuda_device_order="PCI_BUS_ID",
                         native_uuid=card.uuid, logical_device=0, plan_reclaim_mib=None,
                         binary=_artifact(plan.executable, plan.files[0]), model=_artifact(Path(entry["model"]), plan.files[2]),
                         shipped_profiles=[evidence.fingerprint(path) for path, _ in profiles])
    if profile_identity(plan) != profiles:
        raise TrialStop("failed", ErrorCode.CONFLICT, "artifacts_changed")
    return config, spec, plan, profiles, configuration


def _probe(args, capture, sensor, cards, card, source_sha):
    _, _, plan, profiles, configuration = _configuration(args, card)
    capture.record("configuration", **configuration)

    # Hashing is completed before the timed window and recorded as a warm file read.
    ram, gpu = capture.sample(sensor, card.uuid, "preflight")
    _minimum(ram, gpu, 40, 8)
    deadline = time.monotonic() + args.seconds
    version = ManagedMemory._native_query(plan, "--version", deadline)
    if version != _UPSTREAM[source_sha]:
        raise TrialStop("failed", ErrorCode.CONFLICT, "binary_version_mismatch")
    capture.record("binary_version", version=version.decode("ascii"))
    try:
        ordinals = sensor.compute_ordinals()
    except NVMLObservationError as error:
        capture.nvml_error(error, "gpu_binding")
        capture.stop("observation_unavailable", ErrorCode.OBSERVATION, error.reason)
    bound = _physical_gpu(cards, ordinals, 0, dict(plan.environment), deadline)
    if bound.uuid != card.uuid:
        raise TrialStop("failed", ErrorCode.OWNERSHIP, "uuid_mismatch")
    command = command_for(plan, bound.uuid, bound.index)
    baseline_ram, baseline_gpu = capture.sample(sensor, card.uuid, "before")
    _minimum(baseline_ram, baseline_gpu, 40, 8)

    def verify(ram, gpu):
        if (ram.changed_pressure(baseline_ram)
                or ram.available < baseline_ram.available - 4 * _GIB):
            capture.stop("safety_stop", ErrorCode.RAM, "probe_ram_margin_or_pressure")
        if gpu.total != baseline_gpu.total:
            capture.stop("observation_unavailable", ErrorCode.OBSERVATION, "gpu_capacity_changed")
        if gpu.free < baseline_gpu.free - 2 * _GIB:
            capture.stop("safety_stop", ErrorCode.VRAM, "probe_vram_margin")

    def inspect(pid):
        capture.recovery = "unverified"
        capture.record("owned_probe", pid=pid, started=_pid_start(pid), uuid=card.uuid)
        verify(*capture.sample(sensor, card.uuid, "gated", pid))

    def observe(pid):
        try:
            executable = Path(f"/proc/{pid}/exe").stat()
        except FileNotFoundError:
            return  # The pidfd may become ready between the runner's check and this read.
        if (executable.st_dev, executable.st_ino) != plan.files[0][:2]:
            return  # The Python gate may not have called exec yet.
        observed = capture.sample(sensor, card.uuid, "during", pid)
        if observed is not None:
            verify(*observed)

    def released(pid, started):
        _, gpu = capture.sample(sensor, card.uuid, "after")
        confirmed = (gpu.total == baseline_gpu.total
                     and not any(row.pid == pid and row.started == started for row in gpu.rows))
        capture.recovery = "confirmed" if confirmed else "unverified"
        capture.record("gpu_release", confirmed=confirmed, pid=pid, started=started,
                       uuid=card.uuid, sample_seq=capture.sequence)
        return confirmed

    def output(raw, returncode):
        capture.record("native_plan", last_during_sample_seq=capture.last_during,
                       plan=details(raw, returncode, command.uuid))
        capture.output = True

    try:
        result = run_probe(plan, command, deadline, lambda: _elapsed(capture, deadline), observe, released,
                           inspect_child=inspect, on_output=output, poll_interval=0.01)
        status = "supported" if result is not None else "unsupported"
    except BasaltError as error:
        if error.code is not ErrorCode.CAPACITY:
            raise
        status = "capacity_refused"
    if profile_identity(plan) != profiles:
        raise TrialStop("failed", ErrorCode.CONFLICT, "artifacts_changed")
    return capture.finish("complete", plan_status=status)


def _passive(args, capture, sensor, card):
    watched = _pid_start(args.watch_pid) if args.watch_pid is not None else None
    capture.record("watch", pid=args.watch_pid, started=watched)
    baseline, initial_gpu = capture.sample(sensor, card.uuid, "before", args.watch_pid)
    _minimum(baseline, initial_gpu, 16, 2)
    deadline = time.monotonic() + args.seconds
    print("Sampling independently. Interrupt the workload promptly on a reported safety stop.", flush=True)
    while time.monotonic() < deadline:
        if args.watch_pid is not None and _pid_start(args.watch_pid) != watched:
            raise TrialStop("observation_unavailable", ErrorCode.OWNERSHIP, "watched_identity_changed")
        ram, gpu = capture.sample(sensor, card.uuid, "window", args.watch_pid)
        if gpu.total != initial_gpu.total:
            capture.stop("observation_unavailable", ErrorCode.OBSERVATION, "gpu_capacity_changed")
        _minimum(ram, gpu, 16, 2)
        if ram.changed_pressure(baseline):
            raise TrialStop("safety_stop", ErrorCode.RAM, "ram_pressure_boundary")
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    return capture.finish("incomplete", code=ErrorCode.DEADLINE, reason="passive_window_elapsed")


def run(args, log):
    capture = Capture(log)
    try:
        bridge_sha, source_sha = _revision(_BRIDGE), _revision(args.basalt_source)
        comfy_sha = _revision(args.comfy_root) if args.comfy_root is not None else None
        display = os.environ.get("XDG_SESSION_TYPE")
        capture.record("begin", format_version=2, stage=args.stage, utc=evidence.now(),
                       bridge_sha=bridge_sha, basalt_source_sha=source_sha, comfy_sha=comfy_sha,
                       kernel=evidence.version(os.uname().release), display=display if display in ("x11", "wayland", "tty") else None,
                       gentoo=Path("/etc/gentoo-release").is_file(), duration_s=args.seconds, tags=args.tag)
        if source_sha not in _UPSTREAM or (args.expected_sha is not None and args.expected_sha != bridge_sha):
            raise TrialStop("failed", ErrorCode.CONFIG, "unexpected_source_sha")
        meminfo = dict(re.findall(r"^(MemTotal|SwapTotal):\s+(\d+) kB",
                                  Path("/proc/meminfo").read_text(), re.MULTILINE))
        ram, swap = (int(meminfo[name]) * 1024 for name in ("MemTotal", "SwapTotal"))
        if not 60 * _GIB <= ram <= 66 * _GIB or swap:
            raise TrialStop("safety_stop", ErrorCode.RAM, "unexpected_host_ram_or_swap")
        try:
            sensor = NVIDIA()
            cards = _gpus()
        except NVMLObservationError as error:
            capture.nvml_error(error, "gpu_inventory")
            capture.stop("observation_unavailable", ErrorCode.OBSERVATION, error.reason)
        except (BasaltError, OSError, ValueError, RuntimeError) as error:
            raise TrialStop("observation_unavailable", ErrorCode.OBSERVATION, "gpu_inventory") from error
        if len(cards) != 1 or (args.uuid is not None and cards[0].uuid != args.uuid):
            raise TrialStop("failed", ErrorCode.OWNERSHIP, "expected_one_bound_gpu")
        card, = cards
        if not _UUID.fullmatch(card.uuid) or not 15 * 1024 <= card.total <= 16 * 1024:
            raise TrialStop("safety_stop", ErrorCode.VRAM, "unexpected_gpu")
        driver = evidence.version(Path("/sys/module/nvidia/version").read_text().strip())
        capture.record("environment", mem_total_bytes=ram, swap_total_bytes=swap, uuid=card.uuid,
                       gpu_index=card.index, gpu_total_mib=card.total, driver=driver)
        if args.stage == "probe":
            _minimum(*capture.sample(sensor, card.uuid, "before_hashing"), 40, 8)
            return _probe(args, capture, sensor, cards, card, source_sha)
        if args.stage == "stage2":
            from tools.b4_stage2 import stage2
            return stage2(args, capture, sensor, cards, card, source_sha, driver,
                          bridge_sha, _UPSTREAM[source_sha], _configuration(args, card))
        return _passive(args, capture, sensor, card)
    except ProbeRecoveryError:
        return capture.finish("recovery_unverified", code=ErrorCode.STOP, reason="owned_gpu_release")
    except TrialStop as stop:
        return capture.finish(stop.outcome, code=stop.code, reason=stop.message)
    except KeyboardInterrupt:
        return capture.finish("interrupted", code=ErrorCode.CANCELLED)
    except BasaltError as error:
        outcome = {
            ErrorCode.DEADLINE: "incomplete", ErrorCode.OBSERVATION: "observation_unavailable",
        }.get(error.code, "failed")
        return capture.finish(outcome, code=error.code)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return capture.finish("observation_unavailable", reason=type(error).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("probe", "stage2", "baseline", "load", "generate", "checkpoint", "wake", "vision"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--basalt-source", type=Path, required=True)
    parser.add_argument("--uuid", type=str.lower)
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--watch-pid", type=int)
    parser.add_argument("--tag", action="append", default=[], choices=("idle", "xfce", "xfce-mixed"))
    parser.add_argument("--settings", type=Path, help="Reuse paths from an existing private B-2 or B-3 settings file.")
    parser.add_argument("--comfy-root", type=Path, help="Optional ComfyUI provenance. Omit for the standalone probe.")
    parser.add_argument("--expected-sha")
    parser.add_argument("--stage1-log", type=Path)
    parser.add_argument("--bounds", type=Path)
    parser.add_argument("--bounds-evidence", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--initial-through", choices=("load", "chat", "sleep", "wake", "unload", "cold_reload"),
                        help="Collect only the approved first-run prefix, then shut down.")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--context", type=int)
    parser.add_argument("--kv", choices=KV_FORMATS)
    args = parser.parse_args()
    if not 0 < args.seconds <= 300 or (args.watch_pid is not None and args.watch_pid < 1):
        parser.error("Use a positive PID and a duration between 0 and 300 seconds.")
    if args.uuid is not None and not _UUID.fullmatch(args.uuid):
        parser.error("Use the full physical GPU UUID.")
    if args.settings is not None:
        try:
            data = read_settings(args.settings, "existing acceptance settings")
            for arg, key in (("root", "basalt_root"), ("python", "basalt_python")):
                if getattr(args, arg) is None and key in data:
                    setattr(args, arg, Path(data[key]))
            if args.stage not in ("probe", "stage2") and args.comfy_root is None and "comfy_root" in data:
                args.comfy_root = Path(data["comfy_root"])
        except (BasaltError, TypeError):
            parser.error("Use a private acceptance settings file with valid installation paths.")
    if args.stage in ("probe", "stage2") and (args.watch_pid is not None or not all((
            args.root, args.python, args.model, args.context and args.context > 0, args.kv))):
        parser.error("Probe needs root, Python, model, positive context and KV. It watches its own process.")
    if args.stage == "stage2":
        if args.stage1_log is None or (args.execute and (args.bounds is None or args.bounds_evidence is None)):
            parser.error("Stage 2 needs a Stage 1 JSONL; execution also needs reviewed bounds and their evidence.")
        if args.initial_through is not None and not args.execute:
            parser.error("--initial-through requires --execute and a source-reviewed admission budget.")
    elif any((args.stage1_log, args.bounds, args.bounds_evidence, args.execute, args.initial_through)):
        parser.error("Stage 2 inputs can only be used with the stage2 command.")
    args.output = args.output.resolve()
    if any(args.output.is_relative_to(root) for root in (Path("/tmp"), Path("/var/tmp"), Path("/run"))):
        parser.error("Use a persistent evidence directory.")
    try:
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as log:
            status = run(args, log)
    except OSError:
        parser.exit(2, "Cannot create or write the private evidence file. Use a new filename in an existing directory.\n")
    print("Evidence complete." if status == 0 else "Evidence incomplete or stopped. Inspect the end record.", flush=True)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
