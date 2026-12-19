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
