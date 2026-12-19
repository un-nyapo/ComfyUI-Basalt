"""Probe the pinned ComfyUI memory paths without initializing CUDA."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess
import sys


comfy_dir = Path(sys.argv[1]).resolve()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=comfy_dir, text=True).strip()
assert sha in {"7f20a415bf002e077efb04698fe8e49bf610a01c", "48fda4d98b8af6057f294cc2e41f2d1750149455"}
sys.path.insert(0, str(comfy_dir))
sys.argv = [sys.argv[0], "--cpu"]

from comfy import options

options.enable_args_parsing()

import torch
from comfy import memory_management as memory, model_management as models
from comfy_execution import caching

target, other = torch.device("cuda:0"), torch.device("cuda:1")
target_model, other_model = Mock(), Mock()
target_model.device, other_model.device = target, other
target_model.model_unload.return_value = True
target_model.model_offloaded_memory.return_value = 32
target_model.model_memory.return_value = 100
target_model.is_dead.return_value = False
active_reference = target_model.model

with (
    patch.object(models, "current_loaded_models", [target_model, other_model]),
    patch.object(models, "cleanup_models_gc"),
    patch.object(models, "get_free_memory", return_value=0),
    patch.object(models, "soft_empty_cache") as empty,
    patch.object(models, "ensure_pin_budget", return_value=False) as budget,
    patch.object(models, "ensure_pin_registerable", return_value=False) as register,
):
    assert models.free_memory(100, None, ram_required=500) == []
    target_model.model_unload.assert_not_called()
    empty.assert_not_called()
    budget.assert_not_called()
    register.assert_not_called()
    other_model.model_unload.assert_not_called()
    print("device=None and ram_required do not evict models or pins PASS")

    assert models.free_memory(100, target, pins_required=60, ram_required=500) == [target_model]
    target_model.model_unload.assert_called_once_with(100)
    assert models.current_loaded_models == [other_model] and target_model.model is active_reference
    other_model.model_unload.assert_not_called()
    budget.assert_called_once_with(60)
    register.assert_called_once_with(60)
    empty.assert_called_once()
    print("target-only managed model eviction; pin request not a RAM guarantee PASS")

cache = caching.RAMPressureCache(caching.CacheKeySetInputSignature)
cache.generation = 2
cache.used_generation.update(previous=1, present=2)
cache.timestamps.update(previous=1, present=2)
held = torch.ones(4)
cache.cache.update(previous=SimpleNamespace(outputs=[[held]]), present=SimpleNamespace(outputs=[[torch.zeros(4)]]))
assert memory.extra_ram_release(1000) == 0
memory.set_ram_cache_release_state(cache.ram_release, 500)
try:
    with patch.object(caching, "virtual_memory_available",
                      side_effect=lambda: 0 if "previous" in cache.cache else 1200):
        assert memory.extra_ram_release(1000) > 0
        assert list(cache.cache) == ["present"] and held.tolist() == [1, 1, 1, 1]
        assert memory.extra_ram_release(1000) == 0
finally:
    memory.set_ram_cache_release_state(None, 0)
assert not torch.cuda.is_initialized()
print(f"only inactive cache entry removed; live tensor reference preserved PASS ({sha})")

# Check a protected model on the same device as well as a live model on the other device.
protected = Mock(device=target)
other_model.reset_mock()
target_model.reset_mock()
allocator_cache = {target: 8, other: 4}
live_other = other_model.model


def empty_unused_allocator():
    # Emulate the all-device loop in Torch native emptyCache.
    for device in allocator_cache:
        allocator_cache[device] = 0


with (
    patch.object(models, "current_loaded_models", [target_model, protected, other_model]),
    patch.object(models, "cleanup_models_gc"),
    patch.object(models, "get_free_memory", return_value=0),
    patch.object(models, "soft_empty_cache", side_effect=empty_unused_allocator) as empty,
):
    assert models.free_memory(100, target, keep_loaded=[protected, other_model]) == [target_model]
    target_model.model_unload.assert_called_once()
    protected.model_unload.assert_not_called()
    other_model.model_unload.assert_not_called()
    assert models.current_loaded_models == [protected, other_model] and other_model.model is live_other
    empty.assert_called_once()
    assert allocator_cache == {target: 0, other: 0}

assert not torch.cuda.is_initialized()
print("Protected and unrelated live models preserved; optional allocator side effect modeled separately PASS")

# Exercise the fixed upstream's real model_unload branch with a patcher double.
gib = 1 << 30
card_total, candidate_bound = 16 * gib, 4 * gib
patcher = Mock(parent=None, load_device=target, offload_device=torch.device("cpu"))
patcher.loaded_size.return_value = candidate_bound
patcher.model_size.return_value = candidate_bound
candidate = models.LoadedModel(patcher)
candidate.real_model = Mock()
candidate.model_finalizer = Mock()
protected.reset_mock()
other_model.reset_mock()
with (
    patch.object(models, "current_loaded_models", [candidate, protected, other_model]),
    patch.object(models, "cleanup_models_gc"),
    patch.object(models, "get_free_memory", return_value=card_total),
    patch.object(models, "DISABLE_SMART_MEMORY", False),
    patch.object(models, "soft_empty_cache") as empty,
):
    evicted = models.free_memory(card_total + candidate_bound, target, keep_loaded=[protected, other_model],
                                 for_dynamic=False, pins_required=0)
    assert evicted == [candidate] and models.current_loaded_models == [protected, other_model]
    patcher.detach.assert_called_once_with(True)
    patcher.partially_unload.assert_not_called()
    protected.model_unload.assert_not_called()
    other_model.model_unload.assert_not_called()
    empty.assert_called_once()

assert not torch.cuda.is_initialized()
print(f"R05: capacity plus candidate bound forces only the selected whole detach PASS ({sha})")
