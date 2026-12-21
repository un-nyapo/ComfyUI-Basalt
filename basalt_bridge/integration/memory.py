"""Observe shared Linux/NVIDIA memory and evict only on the matching Torch device."""

import hashlib
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import strict_json
from ..types import BasaltError, ErrorCode
from .cold_admission import SharedColdLoad, TrialMeasurement
from .observation_gate import observation_scope, observation_window, observe_read
from .memory_observation import NVIDIA, RAM, cuda_bound_uuid, display_process, read_ram
from .planning import PlanBudget, command_for, profile_identity, run_probe
from .process import _process_stat

_LOG = logging.getLogger(__name__)
_MIB = 1024**2
_STARTUP_CONTEXTS = {}
_CHECKED_VERSIONS = {b"v0.7.3", b"v0.8.0"}
_STOCK_WEBSOCKET = "3727e903705dba69924c390775a0d6aedfeb717400800e08793fcb77a8c331da"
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


def _topology(cards):
    return tuple(sorted((card.index, card.uuid, card.bus, card.total) for card in cards))


def _physical_gpu(cards, ordinals, index, environment, deadline):
    """Prove that Basalt's NVML choice and its actual CUDA rebind agree."""
    try:
        if index < 0 or not ordinals or len({uuid for _, uuid in ordinals}) != len(ordinals):
            raise ValueError
        by_uuid = {card.uuid: card for card in cards}
        # Native starts with NVML order, irrespective of the incoming CUDA_DEVICE_ORDER.
        visible = environment.get("CUDA_VISIBLE_DEVICES")
        if visible is None:
            native_index, uuid = ordinals[index]
            token = str(native_index)
        else:
            tokens = [word.strip() for word in visible.split(",")]
            if any(word in ("", "-1") for word in tokens[:index + 1]):
                raise ValueError
            token = tokens[index]
            if token.isascii() and token.isdecimal() and len(token) <= 4:
                _, uuid = ordinals[int(token)]
            elif token.startswith("GPU-"):
                uuid, = [item for _, item in ordinals if ("GPU-" + item[4:]).startswith(token)]
            else:
                raise ValueError
        card = by_uuid[uuid]
        bound = dict(environment, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=token)
        if cuda_bound_uuid(bound, deadline) == uuid:
            return card
    except (KeyError, IndexError, ValueError):
        pass
    raise _vram("Cannot verify the Basalt GPU number against the actual CUDA device UUID.")


def _session_pids(leader):
    pids = {}
    if leader is None:
        return pids
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                state, session, started = _process_stat(entry)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                # A hidepid mount cannot prove that a concealed PID is outside
                # the managed process's session.
                raise _unavailable() from None
            if session == leader and state not in (b"Z", b"X"):
                pids[int(entry.name)] = started
        return pids
    except (OSError, ValueError, IndexError):
        raise _unavailable() from None


def _pid_start(pid):
    return _process_stat(Path(f"/proc/{pid}"))[2]


def _gpu_key(card, cuda):
    return (Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
            Path("/sys/module/nvidia/version").read_text(encoding="ascii").strip(),
            card.uuid, card.bus, card.total, os.getpid(), _pid_start(os.getpid()),
            os.environ.get("CUDA_VISIBLE_DEVICES"), cuda.get_allocator_backend(), os.environ.get("CUDA_DEVICE_ORDER"))


def record_startup_contexts(extension, folders):
    """Capture only the local process charge before queuing, without initializing CUDA."""
    try:
        from comfy.cli_args import args
        from comfy import model_management
        import torch

        cuda = torch.cuda
        if not cuda.is_initialized() or model_management.current_loaded_models or args.enable_manager:
            return
        for directory in folders:
            path = Path(directory)
            if not path.exists():
                continue
            for item in path.iterdir():
                if (item.resolve() == extension or item.name.endswith(".disabled") or item.name == "__pycache__"
                        or (item.is_file() and item.suffix != ".py")):
                    continue
                if args.disable_all_custom_nodes and item.name not in args.whitelist_custom_nodes:
                    continue
                if item.is_dir() and not ((item / "__init__.py").exists() or (item / "prestartup_script.py").exists()):
                    continue
                if (item.name == "websocket_image_save.py" and item.stat().st_size <= 16384
                        and hashlib.sha256(item.read_bytes()).hexdigest() == _STOCK_WEBSOCKET):
                    continue
                # Startup order alone cannot establish what a third-party extension allocated.
                return
        sensor = observe_read(NVIDIA)
        # Only the current initialized device is sampled. No CUDA device switch at startup.
        device = cuda.current_device()
        uuid = _torch_uuid(cuda, device)
        for card in _gpus():
            if uuid != card.uuid or _allocator(cuda, device) != (0, 0):
                continue
            state = observe_read(sensor.snapshot, card.uuid)
            scope = _gpu_key(card, cuda)
            own = [row for row in state.rows if (row.pid, row.started) == scope[4:6]]
            if len(own) == 1 and own[0].compute and not own[0].graphics:
                _STARTUP_CONTEXTS.setdefault(scope, own[0].used)
    except (BasaltError, OSError, RuntimeError, AttributeError, KeyError, ValueError):
        # Telemetry is optional at extension registration. Admission still checks ownership.
        _LOG.debug("Managed startup CUDA context could not be attributed.")


def _torch_uuid(cuda, device):
    return "gpu-" + str(cuda.get_device_properties(device).uuid).lower().removeprefix("gpu-")


def _allocator(cuda, device):
    if device is None:
        return 0, 0
    if cuda.get_allocator_backend() not in ("native", "cudaMallocAsync"):
        raise _vram("Unsupported ComfyUI CUDA allocator.")
    stats = observe_read(cuda.memory_stats, device)
    active = int(stats["active_bytes.all.current"])
    reserved = int(stats["reserved_bytes.all.current"])
    if active < 0 or reserved < active:
        raise _vram("Inconsistent ComfyUI allocator observations.")
    return active, reserved


def _gpu_roles(observed):
    return tuple((row.pid, row.started, row.compute, row.graphics) for row in observed.rows)


def _vram(message):
    return BasaltError(ErrorCode.VRAM, message)


@dataclass(frozen=True)
class _Candidate:
    loaded: object
    resident: int
    ram: int
    torch_storage: tuple
    extra_gpu: int
    full_detach: bool = False


class _UnattributedGPU(BasaltError):
    def __init__(self, message):
        super().__init__(ErrorCode.VRAM, message)


@dataclass
class Admission:
    start_ram: RAM | None = None
    candidates: tuple | None = None
    evicted: list = field(default_factory=list)
    recovered_ram: bool = False
    flushed: bool = False
    plan_attempted: bool = False
    plan_budget: PlanBudget | None = None
    allow_shared_cold: bool = False
    shared: SharedColdLoad | None = None


class ManagedMemory:
    # Only an internal verification factory can supply measured qualification.
    _qualification = None

    def __init__(self, gpu, environment, *, plan, floor_mib, history, deadline=None, qualification=None):
        from comfy.cli_args import args
        from comfy import model_management, model_patcher
        import torch

        if args.max_concurrent_workflows != 1:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed memory requires --max-concurrent-workflows 1.")
        deadline = time.monotonic() + 5 if deadline is None else deadline
        self._sensor = observe_read(NVIDIA)
        self._verify_version(plan, deadline)
        self._ordinals = observe_read(self._sensor.compute_ordinals)
        cards = observe_read(_gpus)
        self._topology = _topology(cards)
        card = _physical_gpu(cards, self._ordinals, 0 if gpu is None else gpu, dict(environment), deadline)
        self.uuid = card.uuid
        self._management = model_management
        self._patcher_types = (model_patcher.ModelPatcher, model_patcher.ModelPatcherDynamic)
        self._cuda = torch.cuda
        try:
            devices = {i: observe_read(_torch_uuid, self._cuda, i)
                       for i in range(observe_read(self._cuda.device_count))}
            matches = [i for i, uuid in devices.items() if uuid == self.uuid]
            self._devices = devices
            self._card_at_start = card
            self._device = torch.device("cuda", matches[0]) if matches else None
            self._epoch = observe_read(_gpu_key, card, self._cuda)
        except (AttributeError, RuntimeError, OSError, ValueError) as error:
            raise _unavailable() from error
        if len(matches) > 1:
            raise _unavailable()
        self._seen = {}
        self._leader = None
        self._floor = floor_mib * _MIB
        self._plan = plan
        self._history = history
        self._qualification = qualification
        self._native_verified = False
        entry, = strict_json(plan.config_json.encode())["models"]
        self._native_reserve = entry["ram-reserve-mib"] * _MIB
        self._min_free_vram = entry.get("min-free-vram-mib", 0) * _MIB
        self._saved_vram = None
        self._sleep_sample = None
        self._sleep_pids = set()
        self._pending_budget = None
        self._load_base = None
        self._load_peak = (0, 0)
        self._load_pids = None

    @staticmethod
    def _native_query(plan, option, deadline):
        remaining = min(2, deadline - time.monotonic())
        if remaining <= 0:
            raise BasaltError(ErrorCode.DEADLINE, "Managed native verification exceeded its deadline.")
        try:
            result = subprocess.run([str(plan.executable), option], cwd=plan.root, env=dict(plan.environment),
                                    check=True, timeout=remaining, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if len(result.stdout) <= 65536:
                return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        raise BasaltError(ErrorCode.UNSUPPORTED, "Cannot verify native Basalt capabilities.")

    def _verify_version(self, plan, deadline):
        version = self._native_query(plan, "--version", deadline)
        if version not in _CHECKED_VERSIONS:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Cannot verify the GPU binding rules of this Basalt version.")
        return version

    def _verify_native(self, deadline):
        if not self._native_verified:
            flags = self._native_query(self._plan, "--list-flags", deadline).splitlines()
            if self._native_reserve <= 0 or b"--ram-reserve-mib" not in flags:
                raise BasaltError(ErrorCode.UNSUPPORTED, "Cannot verify a positive native Basalt RAM guard.")
            self._native_verified = True

    def _snapshot(self):
        try:
            if observe_read(_gpu_key, self._card_at_start, self._cuda) != self._epoch:
                raise _vram("Managed GPU observation changed. Re-evaluate the device and its ownership.")
            gpu = observe_read(self._sensor.snapshot, self.uuid)
            if self._device is not None and observe_read(_torch_uuid, self._cuda, self._device) != self.uuid:
                raise _vram("ComfyUI CUDA index no longer maps to the Managed GPU UUID.")
            return gpu
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            raise _vram("Cannot verify the Managed GPU observation.") from error

    def _verify_binding(self):
        if observe_read(self._sensor.compute_ordinals) != self._ordinals or _topology(observe_read(_gpus)) != self._topology:
            raise _vram("Managed GPU inventory changed before Load or Wake.")

    @staticmethod
    def _patch_storage(patcher, torch):
        from comfy.weight_adapter.lora import LoRAAdapter

        def tensors(value):
            if type(value) is torch.Tensor:
                yield value
            elif type(value) in (tuple, list):
                for child in value:
                    yield from tensors(child)
            elif value is not None and type(value) not in (int, float):
                raise ValueError("unrecognized stock patch storage")

        for patches in patcher.patches.values():
            for strength, value, base_strength, offset, function in patches:
                if type(strength) not in (int, float) or type(base_strength) not in (int, float):
                    raise ValueError("unrecognized weight patch strength")
                if offset is not None or function is not None:
                    raise ValueError("unrecognized weight patch callable or offset")
                if type(value) is LoRAAdapter:
                    yield from tensors(value.weights)
                elif type(value) is tuple and len(value) == 2 and value[0] in ("diff", "set"):
                    yield from tensors(value[1])
                else:
                    raise ValueError("unrecognized weight patch")

    def _bound(self, loaded):
        """Bound stock detach paths, including copies of storage shared by tensor views."""
        try:
            patcher = loaded.model
            if type(patcher) not in self._patcher_types or str(patcher.offload_device) != "cpu":
                return None
            transformer = patcher.model_options["transformer_options"]
            if (patcher.object_patches or patcher.object_patches_backup or patcher.weight_wrapper_patches
                    or patcher.attachments or patcher.injections or patcher.forced_hooks or patcher.hook_patches
                    or patcher.hook_backup or transformer.get("patches") or transformer.get("patches_replace")
                    or patcher.model_options.get("model_function_wrapper") is not None
                    or vars(patcher).keys() & {"detach", "unpatch_model", "partially_unload", "model_patches_to"}
                    or any(values for group in patcher.callbacks.values() for values in group.values())
                    or any(values for group in patcher.wrappers.values() for values in group.values())):
                return None
            module = patcher.model
            if getattr(module, "comfy_writable", False):
                return None
            if patcher.is_dynamic():
                pins = module.dynamic_pins[self._device]
                subsets = ("weights", "weights-fast", "weights-loaded", "patches", "patches-fast", "patches-loaded")
                host_buffers = sum(pins[name][0].size for name in subsets)
                if (pins["prompt_refs"] and host_buffers
                        or any(mod._pins[name].get("dirty", False) for name in subsets for mod, _ in pins[name][1])):
                    return None
                vbar = module.dynamic_vbars.get(self._device)
                extra_gpu = vbar.loaded_size() if vbar is not None else 0
            else:
                host_buffers = extra_gpu = 0
            if any(type(size) is not int or size < 0 for size in (host_buffers, extra_gpu)):
                return None
            torch_storage = {}
            copy_bytes = 0
            torch = self._management.torch
            from comfy.model_patcher import LowVramPatch

            for submodule in module.modules():
                cls = type(submodule)
                if (not cls.__module__.startswith(("comfy.", "torch.nn."))
                        or cls._apply is not torch.nn.Module._apply or cls.to is not torch.nn.Module.to
                        or vars(submodule).keys() & {"to", "_apply"}):
                    return None
                for name in ("weight_function", "bias_function", "weight_lowvram_function", "bias_lowvram_function"):
                    functions = getattr(submodule, name, None)
                    if functions is None:
                        continue
                    for function in functions if type(functions) in (list, tuple) else (functions,):
                        if (type(function) is not LowVramPatch or function.patches is not patcher.patches
                                or function.prepared_patches is not None
                                or function.convert_func is not None or function.set_func is not None):
                            return None
            weights = [tensor for _, tensor in module.named_parameters(remove_duplicate=False)]
            weights.extend(tensor for _, tensor in module.named_buffers(remove_duplicate=False))
            weights.extend(value.weight for value in patcher.backup.values())
            weights.extend(value[1] for value in patcher.backup_buffers.values())
            weights.extend(self._patch_storage(patcher, torch))
            for tensor in weights:
                if type(tensor) not in (torch.Tensor, torch.nn.Parameter) or tensor.layout != torch.strided:
                    return None
                storage = tensor.untyped_storage()
                size = storage.nbytes()
                address = storage.data_ptr()
                device = storage.device
                if device.type != "cpu" and device != self._device:
                    return None
                # Separate tensor views may allocate separate CPU copies during Module.to().
                # Deduplicate physical addresses only when proving CUDA allocator ownership.
                copy_bytes += max(size, tensor.numel() * tensor.element_size())
                if device.type != "cpu" and size:
                    torch_storage[address] = size
            resident = max(loaded.model_loaded_memory(), sum(torch_storage.values()) + extra_gpu)
            scratch = max(0, module.model_offload_buffer_memory)
            ram = max(loaded.model_memory(), copy_bytes) + host_buffers + scratch
            if type(resident) is int and type(ram) is int and 0 < resident and 0 < ram:
                return _Candidate(loaded, resident, ram, tuple(torch_storage.items()), extra_gpu, bool(patcher.patches))
        except (AttributeError, KeyError, TypeError, RuntimeError, ValueError):
            return None
        return None

    def _models(self):
        if self._device is None:
            return ()
        try:
            return tuple(loaded for loaded in self._management.current_loaded_models
                         if loaded.device == self._device and loaded.model is not None
                         and not loaded.is_dead() and loaded.model_loaded_memory())
        except (AttributeError, RuntimeError, ValueError) as error:
            raise _vram("Cannot inspect the target ComfyUI model inventory.") from error

    def _shared_module(self, model):
        def entities(module):
            modules = {id(member) for member in module.modules()}
            storage = {tensor.untyped_storage()._cdata for tensor in (*module.parameters(), *module.buffers())}
            return modules, storage

        try:
            modules, storage = entities(model.model.model)
            for other in self._management.current_loaded_models:
                if other is not model and other.model is not None:
                    other_modules, other_storage = entities(other.model.model)
                    if modules & other_modules or storage & other_storage:
                        return True
            return False
        except (AttributeError, RuntimeError, TypeError, ValueError) as error:
            raise _vram("Cannot prove the selected model is independent of protected ComfyUI models.") from error

    def _inventory(self, models):
        bounds = [self._bound(model) for model in models]
        if any(bound is None for bound in bounds):
            raise _vram("A live ComfyUI model has no safe, verifiable detach budget.")
        # A shared module, even via a different patcher, could move too.
        if any(self._shared_module(model) for model in models):
            raise _vram("A target ComfyUI model shares its live module with another managed entry.")
        return bounds

    def _allocator_proves(self, active, inventory):
        storages = dict(item for bound in inventory for item in bound.torch_storage)
        if self._cuda.get_allocator_backend() == "cudaMallocAsync":
            # The default CUDA memory pool reports used bytes, but has no per-block snapshot.
            return active == sum(storages.values())
        if not active:
            return not storages
        blocks = {}
        for segment in observe_read(self._cuda.memory_snapshot):
            if segment["device"] == self._device.index:
                for block in segment["blocks"]:
                    if block["state"] != "inactive":
                        blocks[block["address"]] = (block["requested_size"], block["size"], block["state"])
        return (sum(size for _, size, _ in blocks.values()) == active and
                all(state == "active_allocated" and size == storages.get(address)
                    for address, (size, _, state) in blocks.items()) and blocks.keys() == storages.keys())

    def _check_initial_owners(self, gpu, active, reserved, inventory):
        """Demand positive accounting before evicting in an unmeasured admission."""
        try:
            if not self._allocator_proves(active, inventory):
                raise _vram("The target has a live GPU allocation outside eligible ComfyUI models.")
            own_start = self._epoch[5]
            context = _STARTUP_CONTEXTS.get(self._epoch)
            dynamic_bytes = sum(bound.extra_gpu for bound in inventory)
            own_bytes = reserved + dynamic_bytes
            explained = 0
            observed_own = False
            for row in gpu.rows:
                if row.pid == os.getpid() and row.started == own_start and row.compute and not row.graphics:
                    observed_own = True
                    if row.used != own_bytes and (context is None or row.used != own_bytes + context):
                        message = "Cannot attribute the ComfyUI process charge to its models, allocator, and CUDA context."
                        if row.used > own_bytes:
                            raise _UnattributedGPU(message)
                        raise _vram(message)
                elif row.pid in self._seen and row.started == self._seen[row.pid] and row.used == 0:
                    pass
                elif not observe_read(display_process, row):
                    message = "The target GPU has an unmanaged or unknown process allocation."
                    if row.graphics and not row.compute and row.pid != os.getpid() and row.pid not in self._seen:
                        raise _UnattributedGPU(message)
                    raise _vram(message)
                explained += row.used
            if explained > gpu.used or (own_bytes and not observed_own):
                raise _vram("The target GPU has an unattributed driver allocation.")
            if explained < gpu.used:
                raise _UnattributedGPU("The target GPU has an unattributed driver allocation.")
        except (RuntimeError, AttributeError, KeyError, TypeError, ValueError) as error:
            raise _vram("Cannot attribute live ComfyUI CUDA allocator blocks.") from error

    def _other_devices_idle(self):
        for index, uuid in self._devices.items():
            if uuid != self.uuid:
                if (_allocator(self._cuda, index) != (0, 0)
                        or any(row.pid == os.getpid() and row.used for row in observe_read(self._sensor.snapshot, uuid).rows)
                        or any(loaded.device.index == index and loaded.device.type == "cuda"
                               and loaded.model is not None and not loaded.is_dead() and loaded.model_loaded_memory()
                               for loaded in self._management.current_loaded_models)):
                    return False
        return True

    def _old_ram(self, required, observed):
        from comfy import memory_management, system_memory
        from comfy_execution.caching import RAMPressureCache

        callback = memory_management.extra_ram_release_callback
        if (type(getattr(callback, "__self__", None)) is not RAMPressureCache
                or getattr(callback, "__func__", None) is not RAMPressureCache.ram_release):
            _LOG.info("Managed RAM recovery skipped: no active standard RAM-pressure cache.")
            return
        if not self._other_devices_idle():
            _LOG.info("Managed RAM recovery skipped: cannot isolate another GPU's live references.")
            return
        target = system_memory.virtual_memory_available() + max(0, required - observed.available)
        released = memory_management.extra_ram_release(target, free_active=False)
        _LOG.info("Managed old cache recovery goal_bytes=%d estimated_released_bytes=%d", target, released)

    def _evict(self, candidate, target):
        keep = [entry for entry in self._management.current_loaded_models if entry is not candidate.loaded]
        if candidate.loaded in keep:
            raise _vram("ComfyUI's candidate also matches a protected model.")
        _LOG.info("Managed GPU eviction gpu=%s requested_free_bytes=%d candidate_gpu_bytes=%d candidate_ram_bytes=%d",
                  self.uuid, target, candidate.resident, candidate.ram)
        with self._cuda.device(self._device):
            self._management.free_memory(target, self._device, keep_loaded=keep, for_dynamic=False, pins_required=0)

    def _flush(self):
        with self._cuda.device(self._device):
            self._management.soft_empty_cache()

    def _requirements(self, ram, waking):
        key = (self._plan, self._epoch, ram.limits)
        cold = self._history.get((key, False))
        warm = self._history.get((key, True)) if waking else cold
        unknown = cold is None or warm is None
        requirements = tuple(item for item in (cold, warm) if item is not None)
        ram_goal = self._floor + max([item[0] for item in requirements] + [self._native_reserve if unknown else 0])
        gpu_goal = max([item[1] for item in requirements] + [self._min_free_vram, (self._saved_vram or 0) if waking else 0])
        return key, ram_goal, gpu_goal, unknown

    def _native_plan(self, admission, ram, gpu, leader, deadline, check):
        qualification = self._qualification
        if qualification is None or self._plan.vision != "off" or len(self._topology) != 1:
            return None
        if (qualification.plan != self._plan or qualification.epoch != self._epoch
                or qualification.limits != ram.limits or qualification.profiles != profile_identity(self._plan)):
            raise BasaltError(ErrorCode.CONFLICT, "Native probe qualification no longer matches this Managed launch.")
        if admission.plan_attempted:
            return admission.plan_budget
        if ram.pressured or ram.available < self._floor + qualification.probe_ram:
            raise BasaltError(ErrorCode.RAM, "Insufficient RAM for the native memory probe.")
        if gpu.free < qualification.probe_vram:
            raise _vram("Insufficient measured VRAM for the native memory probe.")
        command = command_for(self._plan, self.uuid, self._card_at_start.index)
        admission.plan_attempted = True

        def observe(pid):
            sample = observe_read(read_ram, pid)
            if sample.changed_pressure(ram) or sample.available < max(self._floor, ram.available - qualification.probe_ram):
                raise BasaltError(ErrorCode.RAM, "Native probe exceeded its RAM scope or safety floor.")
            actual = self._snapshot()
            if actual.total != gpu.total or actual.free < max(0, gpu.free - qualification.probe_vram):
                raise _vram("Native probe exhausted its observed VRAM allowance.")

        estimate = run_probe(
            self._plan, command, deadline, check, observe,
            lambda pid, started: not any(row.pid == pid and row.started == started
                                         for row in self._snapshot().rows),
            inspect_child=observe,
        )
        self._verify_binding()
        check()
        after, actual = observe_read(read_ram, leader), self._snapshot()
        if actual.total != gpu.total:
            raise _vram("GPU capacity changed during native planning.")
        if after.changed_pressure(ram):
            raise BasaltError(ErrorCode.RAM, "RAM scope or pressure changed during native planning.")
        if estimate is not None:
            budget = PlanBudget(estimate, qualification, after, actual.free, actual.total)
            budget.verify(after, actual)
            admission.plan_budget = budget
        return admission.plan_budget

    def prepare(self, *, waking, leader, deadline, check, admission=None):
        """Keep recovery limits across pre-spawn, registration, and dispatch."""
        admission = Admission() if admission is None else admission
        def boundary():
            check()
            if time.monotonic() >= deadline:
                raise BasaltError(ErrorCode.DEADLINE, "Managed memory preparation exceeded its deadline.")

        def read():
            boundary()
            self._track(leader)
            observed_ram = observe_read(read_ram, leader)
            gpu = self._snapshot()
            boundary()
            if observed_ram.changed_pressure(initial):
                raise BasaltError(ErrorCode.RAM, "Managed RAM pressure increased during preparation.")
            return observed_ram, gpu

        boundary()
        # Read Linux limits before a possibly slow GPU or native-driver query.
        initial = observe_read(read_ram, leader)
        self._verify_binding()
        self._load_base = self._pending_budget = None
        self._load_confirmed = False
        if waking and self._saved_vram is None:
            raise _vram("Cannot verify the saved Managed GPU state for Wake.")
        if admission.start_ram is not None and initial.changed_pressure(admission.start_ram, new_child=True):
            raise BasaltError(ErrorCode.RAM, "Managed RAM limits or pressure changed during startup.")
        key, ram_goal, gpu_goal, unknown = self._requirements(initial, waking)
        if unknown:
            self._verify_native(deadline)
        ram, gpu = read()
        if gpu_goal > gpu.total:
            raise _vram("Managed VRAM budget exceeds the physical GPU capacity.")
        plan_budget = None
        if unknown and self._history.get((key, False)) is None:
            if waking and self.used(leader):
                raise _vram("Pre-Wake Managed GPU release is unverified.")
            plan_budget = self._native_plan(admission, ram, gpu, leader, deadline, boundary)
            if admission.plan_attempted:
                ram, gpu = read()
            if plan_budget is not None:
                plan_budget.verify(ram, gpu)
                ram_goal = max(ram_goal, self._floor + plan_budget.ram)
                gpu_goal = max(gpu_goal, plan_budget.vram)
                unknown = False
                if gpu_goal > gpu.total:
                    raise _vram("Native plan budget exceeds the physical GPU capacity.")
        if admission.shared is not None:
            self._shared_window(admission.shared, leader, minimum=admission.shared.minimum)
            return
        if admission.candidates is None:
            admission.candidates = self._models()
        evicted = None
        while True:
            current_models = self._models()
            if any(not any(model is old for old in admission.candidates) for model in current_models):
                raise _vram("Managed ComfyUI model inventory changed during preparation.")
            if evicted is not None and any(model is evicted for model in current_models):
                raise _vram("The selected ComfyUI model still has GPU residency after detach.")
            active, reserved = _allocator(self._cuda, self._device)
            inventory = self._inventory(current_models) if unknown else ()
            if unknown:
                try:
                    self._check_initial_owners(gpu, active, reserved, inventory)
                except _UnattributedGPU:
                    if (waking or plan_budget is not None or not admission.allow_shared_cold or current_models or active or reserved
                            or admission.recovered_ram or admission.evicted or admission.flushed
                            or self._device is None or self._cuda.get_allocator_backend() != "native"
                            or not self._shared_platform(deadline)):
                        raise
                    shared = SharedColdLoad(ram=ram, minimum=gpu_goal)
                    self._shared_window(shared, leader, minimum=gpu_goal, initial_gpu=gpu)
                    admission.shared = shared
                    return
            if waking and any(self._seen.get(row.pid) == row.started and row.used for row in gpu.rows):
                raise _vram("Pre-Wake Managed GPU release is unverified.")
            needs_gpu = gpu.free < gpu_goal or (unknown and (current_models or reserved))
            flush = (needs_gpu and not admission.flushed and reserved > active
                     and (not current_models or (not unknown and gpu.free + reserved - active >= gpu_goal)))
            candidate = None
            if needs_gpu and not flush:
                # Preserve the ordering used by ComfyUI, preferring weights already partly offloaded.
                candidates = inventory if unknown else filter(
                    None, (self._bound(model) for model in current_models if not self._shared_module(model)))
                candidate = next(iter(sorted(
                    (item for item in candidates if not any(item.loaded is entry for entry in admission.evicted)),
                    key=lambda item: (-item.loaded.model_offloaded_memory(),
                                      sys.getrefcount(item.loaded.model), item.loaded.model_memory()),
                )), None)
            required = ram_goal + (candidate.ram if candidate is not None else 0)
            if ram.available < required:
                if admission.recovered_ram:
                    raise BasaltError(ErrorCode.RAM, "Insufficient RAM after Managed memory preparation.")
                admission.recovered_ram = True
                boundary()
                self._old_ram(required, ram)
            elif flush:
                admission.flushed = True
                boundary()
                self._flush()
            elif candidate is not None:
                boundary()
                target = gpu_goal
                if unknown or candidate.full_detach:
                    effective = self._management.get_free_memory(self._device)
                    if not 0 <= effective <= gpu.total:
                        raise _vram("Torch free memory disagrees with the driver's device capacity.")
                    target = gpu.total + candidate.resident
                if self._bound(candidate.loaded) != candidate or self._shared_module(candidate.loaded):
                    raise _vram("The selected ComfyUI model changed before eviction.")
                self._evict(candidate, target)
                evicted = candidate.loaded if unknown or candidate.full_detach else None
                admission.evicted.append(candidate.loaded)
            elif needs_gpu:
                raise _vram("Insufficient confirmed free VRAM or no safe ComfyUI eviction candidate.")
            else:
                break
            ram, gpu = read()

        free = gpu.free
        if unknown:
            ram, second = read()
            if self._models() or _allocator(self._cuda, self._device) != (0, 0) or active:
                raise _vram("The target GPU is not demonstrably idle.")
            self._check_initial_owners(second, 0, 0, ())
            if _gpu_roles(gpu) != _gpu_roles(second):
                raise _vram("GPU process identity changed across idle observations.")
            free = min(free, second.free)
            gpu = second
        if plan_budget is not None:
            plan_budget.verify(ram, gpu)
        if ram.available < ram_goal:
            raise BasaltError(ErrorCode.RAM, "Insufficient RAM at final Managed admission.")
        if free < gpu_goal:
            raise _vram("Insufficient confirmed free VRAM at final Managed admission.")
        if leader is None:
            admission.start_ram = ram
        self._load_base = (key, ram, gpu)
        self._load_requirements = (ram_goal, gpu_goal, unknown)
        self._load_plan_budget = plan_budget
        self._load_peak = (0, 0)
        self._load_pids = {(row.pid, row.started) for row in gpu.rows if row.pid in self._seen}
        self._next_sample = time.monotonic()
        _LOG.info("Managed Auto prepare gpu=%s vram_free_mib=%d ram_available_mib=%d waking=%s idle=%s",
                  self.uuid, free // _MIB, ram.available // _MIB, waking, unknown)
        boundary()

    def _shared_platform(self, deadline):
        if (sys.platform != "linux" or
                "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="ascii").lower()):
            return False
        environment = dict(self._plan.environment, CUDA_VISIBLE_DEVICES="GPU-" + self.uuid[4:],
                           CUDA_DEVICE_ORDER="PCI_BUS_ID")
        return cuda_bound_uuid(environment, deadline, discrete=True) == self.uuid

    def track_owner(self, leader):
        self._track(leader)

    def _shared_sample(self, shared, leader, *, allow_owned=False, monitoring=False, snapshot=None):
        with observation_window():
            self._track(leader)
            ram = observe_read(read_ram, leader)
            gpu = self._snapshot() if snapshot is None else snapshot
            # A registration/engine child may have started during the NVML read.
            self._track(leader)
            if ram.changed_pressure(shared.ram, new_child=leader is not None and not shared.child_scope):
                raise BasaltError(ErrorCode.RAM, "RAM limits or pressure changed during the shared Managed trial.")
            if leader is not None and not shared.child_scope:
                shared.ram = ram
                shared.child_scope = True
            if (observe_read(self._models) or self._cuda.get_allocator_backend() != "native"
                    or _allocator(self._cuda, self._device) != (0, 0)):
                raise _vram("ComfyUI has a live model or allocator reservation during the shared Managed trial.")
            if len(self._topology) > 1:
                for _, uuid, _, _ in self._topology:
                    if uuid != self.uuid and any(
                            self._seen.get(row.pid) == row.started and row.used
                            for row in observe_read(self._sensor.snapshot, uuid).rows):
                        raise _vram("An owned Managed process uses a different physical GPU.")
            signature = shared.sample(gpu, (os.getpid(), self._epoch[5]), self._seen,
                                      allow_owned=allow_owned, monitoring=monitoring)
            return ram, gpu, signature

    def _shared_window(self, shared, leader, *, minimum=0, chat=False, extra=(0, 0), initial_gpu=None):
        first_ram, first_gpu, first_signature = self._shared_sample(
            shared, leader, allow_owned=chat, snapshot=initial_gpu)
        ram, gpu, signature = self._shared_sample(shared, leader, allow_owned=chat)
        if signature != first_signature:
            raise BasaltError(ErrorCode.OBSERVATION, "GPU process identity changed across shared admission observations.")
        required = self._floor + max(self._native_reserve, extra[0])
        if min(first_ram.available, ram.available) < required:
            raise BasaltError(ErrorCode.RAM, "Insufficient RAM before the shared Managed request.")
        if leader is not None:
            owned = self._owned_rows(leader, snapshot=gpu)
            if not chat and owned:
                raise _vram("Managed GPU is still occupied before shared Cold Load.")
            if chat and (not owned or not shared.measurement
                         or frozenset((row.pid, row.started) for row in owned) != shared.measurement.pids):
                raise BasaltError(ErrorCode.OWNERSHIP, "The Managed engine generation changed before the first Chat.")
        shared.admit(first_gpu, gpu, minimum, chat=chat, extra=extra[1])
        shared.roles, shared.own_bytes = signature
        _LOG.info("Managed shared admission phase=%s free_bytes=%d room_bytes=%d known_vram_bytes=%d "
                  "other_bytes=%d ram_available_bytes=%d",
                  "chat" if chat else "load", min(first_gpu.free, gpu.free), shared.floor,
                  max(minimum, extra[1]), shared.highest_other, ram.available)
        return ram, gpu

    def confirm_shared_load(self, shared, leader):
        self._verify_binding()
        ram, gpu = self._shared_window(shared, leader, minimum=shared.minimum)
        shared.measurement = TrialMeasurement.start(ram, gpu, self._seen)
        shared.next_sample = 0

    def monitor_shared(self, shared, leader, *, final=False):
        now = time.monotonic()
        if not final and now < shared.next_sample:
            return
        shared.next_sample = now + 0.25
        ram, gpu, _ = self._shared_sample(shared, leader, allow_owned=True, monitoring=True)
        if shared.chat_engine is not None and shared.chat_engine != frozenset(
                (row.pid, row.started) for row in gpu.rows if self._seen.get(row.pid) == row.started and row.used):
            raise BasaltError(ErrorCode.OWNERSHIP, "The Managed engine generation changed during the first Chat.")
        if ram.available < self._floor:
            raise BasaltError(ErrorCode.RAM, "RAM safety floor was crossed during the shared Managed trial.")
        if gpu.free < shared.floor:
            raise _vram("VRAM headroom fell below the operating floor during the shared Managed trial.")
        if shared.measurement is not None:
            shared.measurement.sample(ram, gpu, self._seen)

    def finish_shared_load(self, shared, leader):
        self.monitor_shared(shared, leader, final=True)
        sample = shared.measurement
        if not sample.pids:
            raise BasaltError(ErrorCode.OWNERSHIP, "Cannot verify the GPU engine after the shared Cold Load.")
        if sample.valid:
            key = (self._plan, self._epoch, shared.ram.limits)
            shared.pending_load = ((key, False), sample.peak)

    def confirm_shared_chat(self, shared, leader, request):
        self._verify_binding()
        scope = (self._plan, self._epoch, shared.ram.limits)
        key = (scope, "chat", hashlib.sha256(request.body).digest())
        ram, gpu = self._shared_window(shared, leader, chat=True, extra=self._history.get(key, (0, 0)))
        shared.measurement = TrialMeasurement.start(ram, gpu, self._seen)
        shared.chat_engine = shared.measurement.pids
        shared.pending_chat = key, None
        shared.next_sample = 0

    def finish_shared_chat(self, shared, leader):
        self.monitor_shared(shared, leader, final=True)
        key, _ = shared.pending_chat
        sample = shared.measurement
        shared.pending_chat = (key, sample.peak) if sample.valid and sample.pids else None

    def remember_shared(self, shared):
        # Only the caller's final publication lock can commit these operation-local observations.
        if shared.pending_load is not None and shared.pending_chat is not None:
            self._remember(*shared.pending_load)
            self._remember(*shared.pending_chat)
        if shared.pending_sleep is not None:
            self._remember(*shared.pending_sleep)

    def confirm_admission(self, leader):
        """Recheck the budget after authenticating the Load/Wake socket and before writing."""
        key, previous, first_gpu = self._load_base
        self._verify_binding()
        ram_goal, gpu_goal, unknown = self._load_requirements
        if self.used(leader):
            raise _vram("Managed GPU is still occupied by the server before Load or Wake.")
        ram, gpu = observe_read(read_ram, leader), self._snapshot()
        if self._load_plan_budget is not None:
            if self._load_plan_budget.qualification.profiles != profile_identity(self._plan):
                raise BasaltError(ErrorCode.CONFLICT, "Basalt profiles changed before Load or Wake dispatch.")
            self._load_plan_budget.verify(ram, gpu)
        if ram.changed_pressure(previous) or ram.available < ram_goal:
            raise BasaltError(ErrorCode.RAM, "Managed RAM changed before Load or Wake dispatch.")
        if gpu.free < gpu_goal or gpu.total != first_gpu.total:
            raise _vram("Managed GPU capacity changed before Load or Wake dispatch.")
        if unknown:
            if self._models() or _allocator(self._cuda, self._device) != (0, 0):
                raise _vram("The target GPU is no longer idle before Load or Wake dispatch.")
            self._check_initial_owners(gpu, 0, 0, ())
            if _gpu_roles(gpu) != _gpu_roles(first_gpu):
                raise _vram("GPU process identity changed before Load or Wake dispatch.")
        self._load_base = (key, ram, gpu)
        self._load_confirmed = True
        self._next_sample = time.monotonic() + 0.25

    def observe_load(self, leader, *, final=False):
        """Sample opportunistically from the existing cancellable HTTP poll."""
        if (self._load_base is None or not self._load_confirmed
                or (not final and time.monotonic() < self._next_sample)):
            return
        self._next_sample = time.monotonic() + 0.25
        _, initial_ram, initial_gpu = self._load_base
        try:
            self._track(leader)
            ram = observe_read(read_ram, leader)
            gpu = self._snapshot()
            if ram.changed_pressure(initial_ram):
                self._load_base = None
                return
            def unrelated(observed):
                return tuple(row for row in observed.rows if self._seen.get(row.pid) != row.started)
            if unrelated(initial_gpu) != unrelated(gpu):
                self._load_base = None
                return
            charges = dict(initial_ram.charges)
            ram_delta = max([initial_ram.available - ram.available, 0]
                            + [charge - charges[group] for group, charge in ram.charges])
            owned = [row for row in gpu.rows if self._seen.get(row.pid) == row.started and row.used]
            gpu_delta = max(initial_gpu.free - gpu.free, sum(row.used for row in owned))
            self._load_peak = (max(self._load_peak[0], ram_delta), max(self._load_peak[1], gpu_delta))
            if final:
                self._load_pids = {(row.pid, row.started) for row in owned}
        except BasaltError:
            self._load_base = None

    def finish_load(self, leader, *, waking):
        self.observe_load(leader, final=True)
        if self._load_base is not None and self._load_pids and (not waking or self._load_pids == self._sleep_pids):
            self._pending_budget = ((self._load_base[0], waking), self._load_peak)
        self._load_base = None

    def remember_load(self):
        if self._pending_budget is not None:
            key, observation = self._pending_budget
            self._pending_budget = None
            self._remember(key, observation)

    def _remember(self, key, observation):
        previous = self._history.pop(key, (0, 0))
        self._history[key] = tuple(max(a, b) for a, b in zip(previous, observation))
        if len(self._history) > 32:
            del self._history[next(iter(self._history))]

    def _track(self, leader):
        if leader is None:
            return
        if self._leader is None:
            try:
                self._leader = leader, observe_read(_pid_start, leader)
            except (OSError, ValueError, IndexError):
                raise _unavailable() from None
        if self._leader[0] != leader:
            raise _vram("Managed GPU observation refers to a different process generation.")
        try:
            actual = observe_read(_pid_start, leader)
        except (FileNotFoundError, ProcessLookupError):
            actual = None
        except (OSError, ValueError, IndexError):
            raise _unavailable() from None
        if actual is not None and actual != self._leader[1]:
            # A reused session number is not authority to adopt the new process.
            return
        self._seen.update(observe_read(_session_pids, leader))

    def _owned_rows(self, leader, snapshot=None):
        self._track(leader)
        rows = []
        cards = observe_read(_gpus)
        if not any(card.uuid == self.uuid for card in cards):
            raise _vram("Managed GPU is missing from physical device telemetry.")
        for card in cards:
            gpu = (snapshot if snapshot is not None else self._snapshot()) if card.uuid == self.uuid else observe_read(
                self._sensor.snapshot, card.uuid)
            for row in gpu.rows:
                if self._seen.get(row.pid) != row.started:
                    continue
                if card.uuid != self.uuid and row.used:
                    raise _vram("An owned Managed process uses a different physical GPU.")
                if row.used:
                    rows.append(row)
        return rows

    def used(self, leader):
        return sum(row.used for row in self._owned_rows(leader))

    def require_ram(self, leader=None):
        ram = observe_read(read_ram, leader)
        if ram.available < self._floor or ram.pressured:
            raise BasaltError(ErrorCode.RAM, "Managed RAM safety floor is not met.")

    def can_sleep(self, leader):
        rows = self._owned_rows(leader)
        used = sum(row.used for row in rows)
        ram = observe_read(read_ram, leader)
        key = (self._plan, self._epoch, ram.limits)
        previous = self._history.get((key, "sleep"), (0, 0))[0]
        safe = not ram.pressured and ram.available >= self._floor + max(used, previous)
        if safe:
            self._sleep_pids = {(row.pid, row.started) for row in rows}
            self._saved_vram = used or self._saved_vram
            self._sleep_sample = (key, ram)
        return safe

    def remember_sleep(self, leader, *, shared=None):
        if self._sleep_sample is None:
            return
        key, initial = self._sleep_sample
        self._sleep_sample = None
        try:
            ram = observe_read(read_ram, leader)
            if ram.changed_pressure(initial):
                return
            charges = dict(initial.charges)
            used = max([0, initial.available - ram.available]
                       + [charge - charges[group] for group, charge in ram.charges])
            observation = ((key, "sleep"), (used, 0))
            if shared is None:
                self._remember(*observation)
            else:
                shared.pending_sleep = observation
        except BasaltError:
            pass

    def released(self, leader, deadline):
        while True:
            with observation_scope(deadline):
                gpu = self._snapshot()
                owned = self._owned_rows(leader, snapshot=gpu)
            if not owned:
                _LOG.info("Managed Auto release gpu=%s owned_vram_mib=0 vram_free_mib=%d", self.uuid, gpu.free // _MIB)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
