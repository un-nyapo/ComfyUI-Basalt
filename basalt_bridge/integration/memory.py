"""Observe shared Linux/NVIDIA memory and evict only on the matching Torch device."""

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ..types import BasaltError, ErrorCode
from .process import _process_stat

_LOG = logging.getLogger(__name__)
_MIB = 1024**2
_RAM_MARGIN = 8192
_UUID = re.compile(r"GPU-[0-9a-f-]{36}", re.IGNORECASE)


def _unavailable():
    return BasaltError(ErrorCode.UNSUPPORTED, "Cannot verify Managed GPU/RAM. Check NVIDIA telemetry and cgroup access.")


def _smi(query):
    try:
        result = subprocess.run(
            ["nvidia-smi", query, "--format=csv,noheader,nounits"], check=True, timeout=2,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        if len(result.stdout) > 1024 * 1024:
            raise ValueError
        return [tuple(cell.strip() for cell in line.split(",")) for line in result.stdout.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _unavailable() from None


@dataclass(frozen=True)
class GPU:
    index: int
    uuid: str
    bus: str
    total: int
    free: int


def _gpus():
    try:
        cards = tuple(GPU(int(index), uuid.lower(), bus.lower(), int(total), int(free))
                      for index, uuid, bus, total, free
                      in _smi("--query-gpu=index,uuid,pci.bus_id,memory.total,memory.free"))
        if (not cards or len({card.uuid for card in cards}) != len(cards)
                or len({card.index for card in cards}) != len(cards)
                or any(not _UUID.fullmatch(card.uuid) or not 0 <= card.free <= card.total or not card.total
                       for card in cards)):
            raise ValueError
        return cards
    except ValueError:
        raise _unavailable() from None


def _physical_gpu(cards, index, visibility):
    by_index = {card.index: card for card in cards}
    try:
        if visibility is None:
            card = by_index[index]
            token = str(index)
        else:
            token = visibility.split(",")[index].strip()
            if token.isascii() and token.isdecimal() and len(token) <= 4:
                card = by_index[int(token)]
            elif token.startswith("GPU-"):
                card, = [card for card in cards if card.uuid.startswith(token.lower())]
            else:
                raise ValueError
        if token.isdecimal() and sorted(cards, key=lambda item: item.bus)[int(token)].uuid != card.uuid:
            raise ValueError
        return card
    except (KeyError, IndexError, ValueError):
        raise BasaltError(ErrorCode.UNSUPPORTED, "Cannot map the Basalt GPU index to a physical NVIDIA GPU UUID.") from None


def _ram_mib():
    try:
        with Path("/proc/meminfo").open(encoding="ascii") as memory:
            available = next(int(line.split()[1]) // 1024 for line in memory if line.startswith("MemAvailable:"))
        lines = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
        for line in lines:
            _, controllers, location = line.split(":", 2)
            if controllers and "memory" not in controllers.split(","):
                continue
            version2 = not controllers
            with Path("/proc/self/mountinfo").open(encoding="ascii") as mounts:
                for mount in mounts:
                    left, right = mount.split(" - ", 1)
                    system, _, options = right.split()
                    if ((version2 and system == "cgroup2")
                            or (not version2 and system == "cgroup" and "memory" in options.split(","))):
                        root, point = left.split()[3:5]
                        mountpoint = Path(point)
                        relative = Path(location).relative_to(root)
                        group = mountpoint / relative
                        if ".." in group.parts:
                            raise ValueError
                        for directory in (group, *group.parents):
                            if not directory.is_relative_to(mountpoint):
                                break
                            limit_name, usage_name = (("memory.max", "memory.current") if version2 else
                                                      ("memory.limit_in_bytes", "memory.usage_in_bytes"))
                            limit_file = directory / limit_name
                            try:
                                limit = limit_file.read_text(encoding="ascii").strip()
                            except FileNotFoundError:
                                # The unified root can omit memory.max.
                                if version2 and directory == mountpoint and root == "/":
                                    continue
                                raise
                            if limit != "max":
                                usage = int((directory / usage_name).read_text(encoding="ascii"))
                                available = min(available, max(0, int(limit) - usage) // _MIB)
                        break
                else:
                    raise ValueError
        return available
    except (OSError, ValueError, StopIteration, IndexError):
        raise _unavailable() from None


def _session_pids(leader):
    pids = set()
    if leader is None:
        return pids
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                state, session, _ = _process_stat(entry)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                # A hidepid mount cannot prove that a concealed PID is outside
                # the managed process's session.
                raise _unavailable() from None
            if session == leader and state not in (b"Z", b"X"):
                pids.add(int(entry.name))
        return pids
    except (OSError, ValueError, IndexError):
        raise _unavailable() from None


class ManagedMemory:
    def __init__(self, gpu, environment):
        from comfy.cli_args import args
        from comfy import model_management
        import torch

        if args.max_concurrent_workflows != 1:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto requires --max-concurrent-workflows 1.")
        card = _physical_gpu(_gpus(), 0 if gpu is None else gpu, dict(environment).get("CUDA_VISIBLE_DEVICES"))
        self.uuid = card.uuid
        self._management = model_management
        try:
            matches = [i for i in range(torch.cuda.device_count())
                       if ("gpu-" + str(torch.cuda.get_device_properties(i).uuid).lower().removeprefix("gpu-")) == self.uuid]
        except (AttributeError, RuntimeError):
            raise _unavailable() from None
        if len(matches) > 1:
            raise _unavailable()
        self._device = torch.device("cuda", matches[0]) if matches else None
        self._seen = set()
        self.wake_mib = None

    def prepare(self, *, waking):
        initial = self._card()
        ram = _ram_mib()
        if ram < _RAM_MARGIN:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto requires memory headroom before Load or Wake.")
        required = self.wake_mib if waking else None
        if self._device is not None and (required is None or initial.free < required):
            # free_memory compares against PyTorch free + reclaimable allocator
            # blocks. For an unknown cold-load requirement, release only the
            # selected GPU's managed models and verify driver-visible bytes.
            with self._management.torch.cuda.device(self._device):
                goal = (initial.total + 1 if required is None else required) * _MIB
                self._management.free_memory(goal, self._device)
                self._management.soft_empty_cache()
        available = self._card().free
        ram_after = _ram_mib()
        _LOG.info("Managed Auto prepare gpu=%s vram_free_mib=%d ram_available_mib=%d wake_mib=%s",
                  self.uuid, available, ram_after, required)
        if ram_after < _RAM_MARGIN:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto has insufficient RAM after GPU preparation. Load or Wake was refused.")
        if available < (required if required is not None else min(512, initial.total)):
            raise BasaltError(ErrorCode.UNSUPPORTED, "The Basalt GPU has insufficient confirmed free VRAM.")

    def _card(self):
        for card in _gpus():
            if card.uuid == self.uuid:
                return card
        raise _unavailable()

    def used(self, leader):
        self._seen.update(_session_pids(leader))
        query = "--query-compute-apps=pid,gpu_uuid,used_gpu_memory"
        used = 0
        try:
            for row in _smi(query):
                pid, uuid, memory = row
                if int(pid) not in self._seen:
                    continue
                if uuid.lower() != self.uuid or int(memory) < 0:
                    raise ValueError
                used += int(memory)
            return used
        except ValueError:
            raise _unavailable() from None

    def can_sleep(self, leader):
        used = self.used(leader)
        ram = _ram_mib()
        self.wake_mib = used if used else None
        _LOG.info("Managed Auto sleep check gpu=%s owned_vram_mib=%d ram_available_mib=%d", self.uuid, used, ram)
        return used > 0 and ram >= used + _RAM_MARGIN

    def released(self, leader, deadline):
        while True:
            used = self.used(leader)
            if used == 0:
                _LOG.info("Managed Auto release gpu=%s owned_vram_mib=0 vram_free_mib=%d", self.uuid, self._card().free)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
