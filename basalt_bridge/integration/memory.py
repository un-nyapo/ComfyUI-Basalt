"""Observe shared Linux/NVIDIA memory and evict only on the matching Torch device."""

import logging
import re
import subprocess
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path

from ..types import BasaltError, ErrorCode
from .process import _process_stat

_LOG = logging.getLogger(__name__)
_MIB = 1024**2
_GIB = 1024**3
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


@dataclass(frozen=True)
class _RAM:
    host: int
    available: int
    total: int


def _ram():
    try:
        with Path("/proc/meminfo").open(encoding="ascii") as memory:
            values = {line.split()[0]: int(line.split()[1]) * 1024 for line in memory
                      if line.startswith(("MemTotal:", "MemAvailable:"))}
        host = available = values["MemAvailable:"]
        total = values["MemTotal:"]
        if not 0 <= host <= total or not total:
            raise ValueError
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
                                if usage < 0 or int(limit) < 0:
                                    raise ValueError
                                available = min(available, max(0, int(limit) - usage))
                        break
                else:
                    raise ValueError
        return _RAM(host, available, total)
    except (OSError, ValueError, KeyError, IndexError):
        raise _unavailable() from None


def _ram_mib():
    # B-2 acceptance tools report MiB. Admission itself works in bytes.
    return _ram().available // _MIB


def _headroom(cache, args, total):
    configured = getattr(cache, "RAM_CACHE_HEADROOM", None)
    # The non-RAM cache modes also publish zero, without an active callback.
    active = getattr(cache, "extra_ram_release_callback", None) is not None
    if type(configured) is int and (configured > 0 or (configured == 0 and active)):
        return configured
    explicit = getattr(args, "cache_ram", None)
    if isinstance(explicit, (list, tuple)) and explicit and type(explicit[0]) in (int, float):
        try:
            return max(0, int(explicit[0] * _GIB))
        except (TypeError, ValueError, OverflowError):
            pass
    return min(10 * _GIB, max(2 * _GIB, total // 10))


def _bytes(entry, method):
    # Extensions may not implement the optional size queries reliably.
    try:
        value = getattr(entry, method)()
    except Exception:
        return None
    return value if type(value) is int and value >= 0 else None


def _eviction_cost(entry):
    loaded = _bytes(entry, "model_loaded_memory")
    if loaded is None:
        loaded = _bytes(entry, "model_memory")
    if loaded is None:
        _LOG.info("Managed Auto skipped a model with unknown resident and total size.")
        return None
    return (11 * loaded + 9) // 10


def _priority(entry):
    # Same keys as ComfyUI free_memory, with stable list order for ties.
    offloaded = _bytes(entry, "model_offloaded_memory") or 0
    return -offloaded, sys.getrefcount(entry.model), _bytes(entry, "model_memory") or 0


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
        from comfy import memory_management, model_management, system_memory
        import torch

        if args.max_concurrent_workflows != 1:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto requires --max-concurrent-workflows 1.")
        card = _physical_gpu(_gpus(), 0 if gpu is None else gpu, dict(environment).get("CUDA_VISIBLE_DEVICES"))
        self.uuid = card.uuid
        self._management = model_management
        self._cache = memory_management
        self._system = system_memory
        self._args = args
        try:
            matches = [i for i in range(torch.cuda.device_count())
                       if ("gpu-" + str(torch.cuda.get_device_properties(i).uuid).lower().removeprefix("gpu-")) == self.uuid]
        except (AttributeError, RuntimeError):
            raise _unavailable() from None
        if len(matches) > 1:
            raise _unavailable()
        self._device = torch.device("cuda", matches[0]) if matches else None
        self._seen = set()

    def _inventory(self):
        try:
            entries = self._management.current_loaded_models
            if not isinstance(entries, list) or len({id(item) for item in entries}) != len(entries):
                raise ValueError
            return tuple(entries)
        except Exception:
            raise BasaltError(ErrorCode.INCONSISTENT, "Cannot read the ComfyUI loaded model list.") from None

    def _eligible(self, entry, entries):
        try:
            if entry.device != self._device or entry.is_dead():
                return False
            patcher = entry.model
            if patcher is None:
                raise ValueError
            if str(getattr(patcher, "offload_device", None)) != "cpu":
                return False
            # A clone sharing the same module could move a protected model too.
            module = getattr(patcher, "model", None)
            for other in entries:
                if other is entry:
                    continue
                protected = other.model
                if protected is patcher or (module is not None and getattr(protected, "model", None) is module):
                    return False
            return True
        except Exception:
            raise BasaltError(ErrorCode.INCONSISTENT, "Cannot verify ComfyUI model ownership for eviction.") from None

    def _recover(self, required, ram, check):
        check()
        try:
            # ComfyUI discounts inactive file pages in its cgroup measurement.
            # Translate the shortfall into a target in the callback's own units.
            target = self._system.virtual_memory_available() + required - ram.available
            self._cache.extra_ram_release(target, free_active=False)
        except Exception:
            _LOG.warning("Managed Auto could not reclaim inactive RAM cache. Rechecking available RAM.")
        check()

    def _current_candidate(self, entry, patcher_ref, entries):
        if not any(item is entry for item in entries):
            return False
        patcher = patcher_ref()
        return patcher is not None and entry.model is patcher and self._eligible(entry, entries)

    def _evict(self, entry, patcher_ref):
        # Size queries and the last interrupt check can run extension code.
        # Never use a stale keep list or move a replacement patcher.
        entries = self._inventory()
        if not self._current_candidate(entry, patcher_ref, entries):
            return False
        keep = [other for other in entries if other is not entry]
        try:
            # Upstream subtracts allocator-visible free memory from the goal.
            # Use its unload_all_models sentinel to avoid a partial detach.
            with self._management.torch.cuda.device(self._device):
                self._management.free_memory(1e30, self._device, keep_loaded=keep)
            return True
        except Exception:
            raise BasaltError(ErrorCode.INCONSISTENT, "ComfyUI model eviction failed. Check loaded models before retrying.") from None

    def _offload_models(self, margin, check):
        entries = self._inventory()
        # Reclaiming an earlier candidate can switch a later LoadedModel to
        # its parent. Snapshot all patchers up front without keeping them alive.
        candidates = [(entry, weakref.ref(entry.model)) for entry in entries if self._eligible(entry, entries)]
        if len(candidates) > 1:
            candidates.sort(key=lambda item: _priority(item[0]))
        recovery_goal = 0
        for entry, patcher_ref in candidates:
            for attempt in range(2):
                check()
                entries = self._inventory()
                if not self._current_candidate(entry, patcher_ref, entries):
                    break
                cost = _eviction_cost(entry)
                if not cost:
                    break
                ram = _ram()
                required = margin + cost
                if ram.available < required:
                    if attempt or required <= recovery_goal:
                        break
                    recovery_goal = required
                    self._recover(required, ram, check)
                    # Revalidate identity, eligibility, cost and available RAM.
                    continue

                check()
                if not self._evict(entry, patcher_ref):
                    break
                ram = _ram()
                card = self._card()
                _LOG.info("Managed Auto eviction estimated_bytes=%d ram_available_bytes=%d vram_free_mib=%d",
                          cost, ram.available, card.free)
                if not any(item is entry for item in self._inventory()):
                    recovery_goal = 0
                # A no-op or partial detach is never retried in this pass.
                break

    def prepare(self, *, waking, check):
        check()
        self._card()
        ram = _ram()
        margin = _headroom(self._cache, self._args, ram.total)
        if ram.available < margin:
            self._recover(margin, ram, check)
            if _ram().available < margin:
                raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto requires RAM headroom before Load or Wake.")
        if self._device is not None:
            self._offload_models(margin, check)
            check()
            try:
                with self._management.torch.cuda.device(self._device):
                    self._management.soft_empty_cache()
            except Exception:
                raise BasaltError(ErrorCode.INCONSISTENT, "ComfyUI GPU cache release failed.") from None
        self.recheck(waking=waking, check=check)

    def recheck(self, *, waking, check):
        check()
        card = self._card()
        ram = _ram()
        _LOG.info("Managed Auto prepare gpu=%s vram_free_mib=%d ram_available_mib=%d waking=%s",
                  self.uuid, card.free, ram.available // _MIB, waking)
        if ram.available < _headroom(self._cache, self._args, ram.total):
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed Auto has insufficient RAM after GPU preparation. Load or Wake was refused.")
        # Pre-Sleep usage includes the expert cache, not the parked state.
        # Basalt checks the actual per-device restoration requirement.
        if card.free < min(512, card.total):
            raise BasaltError(ErrorCode.UNSUPPORTED, "The Basalt GPU has insufficient confirmed free VRAM.")
        check()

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
        ram = _ram()
        margin = _headroom(self._cache, self._args, ram.total)
        _LOG.info("Managed Auto sleep check gpu=%s owned_vram_mib=%d ram_available_mib=%d",
                  self.uuid, used, ram.available // _MIB)
        # Basalt checks host RAM after shrinking the expert cache. Where a
        # tighter cgroup binds, budget even the unshrunk state locally.
        if ram.available < ram.host:
            return used > 0 and ram.available >= margin + used * _MIB
        return ram.available >= margin

    def released(self, leader, deadline):
        while True:
            used = self.used(leader)
            if used == 0:
                _LOG.info("Managed Auto release gpu=%s owned_vram_mib=0 vram_free_mib=%d", self.uuid, self._card().free)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
