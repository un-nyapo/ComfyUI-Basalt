"""Opt-in, standalone Gentoo evidence collection for R01B. No Runtime settings."""

import argparse
import json
import os
import re
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

from basalt_bridge.config import ServerConfig
from basalt_bridge.integration.memory import ManagedMemory, _gpus, _physical_gpu, _pid_start
from basalt_bridge.integration.memory_observation import NVIDIA, read_ram
from basalt_bridge.integration.planning import command_for, profile_identity, run_probe
from basalt_bridge.integration.process import ProcessManager
from basalt_bridge.types import BasaltError, ErrorCode, ModelSpec

_GIB = 1 << 30
_BRIDGE = Path(__file__).resolve().parents[1]
_UPSTREAM = {
    "7bfd9828d1e3884098b591988b09e1d44c4429a0": b"v0.7.3",
    "bb70ebecd4fa0a0413aceaa42922f36b3fe810b7": b"v0.8.0",
}


def git(root, *words):
    return subprocess.check_output(["git", "-C", str(root), *words], text=True, timeout=5).strip()


def run(args, log):
    def record(event, **values):
        print(json.dumps({"event": event, "monotonic_ns": time.monotonic_ns(), **values}),
              file=log, flush=True)

    try:
        source_sha = git(args.basalt_source, "rev-parse", "HEAD")
        bridge_sha = git(_BRIDGE, "rev-parse", "HEAD")
        record("begin", stage=args.stage, bridge_sha=bridge_sha, basalt_source_sha=source_sha,
               uuid=args.uuid, kernel=os.uname().release, display=os.environ.get("XDG_SESSION_TYPE"),
               duration_s=args.seconds, watched_pid=args.watch_pid, tags=args.tag,
               bridge_dirty=bool(git(_BRIDGE, "status", "--porcelain", "--untracked-files=no")),
               basalt_source_dirty=bool(git(args.basalt_source, "status", "--porcelain", "--untracked-files=no")))
        if source_sha not in _UPSTREAM:
            raise BasaltError(ErrorCode.CONFIG, "Use a fixed Basalt source checkout for this evidence.")
        meminfo = dict(re.findall(r"^(MemTotal|SwapTotal):\s+(\d+) kB",
                                  Path("/proc/meminfo").read_text(), re.MULTILINE))
        if not 60 * _GIB <= int(meminfo["MemTotal"]) * 1024 <= 66 * _GIB or int(meminfo["SwapTotal"]):
            raise BasaltError(ErrorCode.RAM, "This trial expects about 64 GiB RAM and swap disabled.")
        record("environment", mem_total_bytes=int(meminfo["MemTotal"]) * 1024,
               swap_total_bytes=int(meminfo["SwapTotal"]) * 1024,
               driver=Path("/sys/module/nvidia/version").read_text().strip())
        sensor = NVIDIA()
        cards = _gpus()
        if len(cards) != 1 or cards[0].uuid != args.uuid:
            raise BasaltError(ErrorCode.OWNERSHIP, "This trial expects exactly one matching physical GPU.")
        card, = cards
        if not 15 * 1024 <= card.total <= 16 * 1024:
            raise BasaltError(ErrorCode.VRAM, "This trial expects a 16 GiB GPU.")

        def sample(phase, pid=None):
            ram, gpu = read_ram(pid), sensor.snapshot(card.uuid)
            record("sample", phase=phase, pid=pid, ram_bytes=ram.available,
                   charges=[(str(group), charge) for group, charge in ram.charges],
                   limits=repr(ram.limits), events=repr(ram.events), pressure=ram.pressured,
                   gpu_free_bytes=gpu.free, gpu_total_bytes=gpu.total,
                   gpu_rows=[asdict(row) for row in gpu.rows])
            return ram, gpu

        watched = _pid_start(args.watch_pid) if args.watch_pid is not None else None
        baseline_ram, baseline_gpu = sample("before", args.watch_pid)
        if baseline_ram.pressured or baseline_ram.available < 16 * _GIB or baseline_gpu.free < 2 * _GIB:
            raise BasaltError(ErrorCode.RAM, "Trial start requires at least 16 GiB RAM and 2 GiB VRAM free.")
        deadline = time.monotonic() + args.seconds

        if args.stage != "probe":
            if args.watch_pid is not None:
                record("watched", pid=args.watch_pid, started=watched)
            print("Recording. Stop the workload promptly if this sampler reports an abort.", flush=True)
            while time.monotonic() < deadline:
                if args.watch_pid is not None and _pid_start(args.watch_pid) != watched:
                    raise BasaltError(ErrorCode.OWNERSHIP, "Watched process identity changed.")
                ram, gpu = sample(args.stage, args.watch_pid)
                if ram.available < 16 * _GIB or ram.changed_pressure(baseline_ram):
                    raise BasaltError(ErrorCode.RAM, "Abort the workload: RAM margin or pressure changed.")
                if gpu.free < 2 * _GIB or gpu.total != baseline_gpu.total:
                    raise BasaltError(ErrorCode.VRAM, "Abort the workload: VRAM margin or capacity changed.")
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        else:
            if baseline_ram.available < 40 * _GIB or baseline_gpu.free < 8 * _GIB:
                raise BasaltError(ErrorCode.RAM, "Probe trial requires at least 40 GiB RAM and 8 GiB VRAM free.")
            config = ServerConfig(basalt_root=str(args.root), basalt_python=str(args.python))
            spec = ModelSpec("r01b-evidence", str(args.model), gpu=0, max_context=args.context, kv=args.kv, vision="off")
            plan = ProcessManager(config).prepare(spec)
            if ManagedMemory._native_query(plan, "--version", deadline) != _UPSTREAM[source_sha]:
                raise BasaltError(ErrorCode.CONFLICT, "Basalt binary version does not match the specified source.")
            bound = _physical_gpu(cards, sensor.compute_ordinals(), 0, dict(plan.environment), deadline)
            if bound.uuid != card.uuid:
                raise BasaltError(ErrorCode.OWNERSHIP, "Basalt launch has a different physical UUID.")
            profiles = profile_identity(plan)
            command = command_for(plan, bound.uuid, bound.index)
            record("configuration", context=command.context, kv=command.kv, gpu=0, vision="off",
                   model_bytes=args.model.stat().st_size, model_device=args.model.stat().st_dev,
                   model_inode=args.model.stat().st_ino, model_mtime_ns=args.model.stat().st_mtime_ns)

            def probe_sample(pid):
                try:
                    ram, gpu = sample("probe", pid)
                except BasaltError as error:
                    if error.code is not ErrorCode.RAM or Path(f"/proc/{pid}").exists():
                        raise
                    return
                if (ram.changed_pressure(baseline_ram) or ram.available < baseline_ram.available - 4 * _GIB):
                    raise BasaltError(ErrorCode.RAM, "Probe reached the trial RAM stop threshold.")
                if gpu.total != baseline_gpu.total or gpu.free < baseline_gpu.free - 2 * _GIB:
                    raise BasaltError(ErrorCode.VRAM, "Probe reached the trial VRAM stop threshold.")

            def inspect(pid):
                record("owned_probe", pid=pid, started=_pid_start(pid), uuid=card.uuid)
                probe_sample(pid)

            def released(pid, started):
                _, actual = sample("probe_exit")
                return not any(row.pid == pid and row.started == started for row in actual.rows)

            result = run_probe(plan, command, deadline, lambda: None, probe_sample, released, inspect_child=inspect)
            if profile_identity(plan) != profiles:
                raise BasaltError(ErrorCode.CONFLICT, "Basalt artifacts changed during the probe.")
            record("plan", supported=result is not None, estimate=asdict(result) if result else None)
        record("end", outcome="observed")
        return 0
    except (BasaltError, KeyboardInterrupt, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        record("end", outcome="aborted", classification=getattr(error, "code", type(error).__name__),
               message=error.message if isinstance(error, BasaltError) else type(error).__name__)
        print(f"Evidence stopped at {args.stage}. Inspect {args.output}.", flush=True)
        return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("probe", "baseline", "load", "generate", "checkpoint", "wake", "vision"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--basalt-source", type=Path, required=True)
    parser.add_argument("--uuid", type=str.lower, required=True)
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--watch-pid", type=int)
    parser.add_argument("--tag", action="append", default=[], help="Non-sensitive environment or trial label.")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--context", type=int)
    parser.add_argument("--kv")
    args = parser.parse_args()
    if not 0 < args.seconds <= 300 or (args.watch_pid is not None and args.watch_pid < 1):
        parser.error("Use a positive PID and a duration between 0 and 300 seconds.")
    if not re.fullmatch(r"gpu-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", args.uuid):
        parser.error("Use the full physical GPU UUID.")
    if args.stage == "probe" and (args.watch_pid is not None or not all((
            args.root, args.python, args.model, args.context, args.kv))):
        parser.error("Probe needs root, Python, model, context and KV. It launches its own watched process.")
    args.output = args.output.resolve()
    if any(args.output.is_relative_to(root) for root in (Path("/tmp"), Path("/var/tmp"), Path("/run"))):
        parser.error("Use a persistent evidence directory.")
    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as log:
        return run(args, log)


if __name__ == "__main__":
    raise SystemExit(main())
