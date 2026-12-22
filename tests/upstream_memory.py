"""Exercise the pinned ComfyUI eviction path with no CUDA hardware."""

import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import torch
from comfy import memory_management as cache
from comfy import model_management as mm

from basalt_bridge.integration import memory

from .test_memory import GIB, MARGIN


class UpstreamMemoryTests(unittest.TestCase):
    def test_partial_load_and_protected_models(self):
        def patcher(index, offload):
            model = Mock(parent=None, load_device=torch.device("cuda", index), offload_device=offload)
            model.model_size.return_value = 40 * GIB
            model.loaded_size.return_value = 12 * GIB
            model.is_dynamic.return_value = False
            return model

        cpu = torch.device("cpu")
        target, unknown, other = patcher(0, cpu), patcher(0, None), patcher(1, cpu)
        entries = [mm.LoadedModel(model) for model in (target, unknown, other)]
        for entry in entries:
            entry.real_model = Mock(return_value=entry.model.model)
            entry.model_finalizer = Mock()

        card = memory.GPU(0, "gpu-00000000-0000-0000-0000-000000000000", "0", 24000, 3000)
        available = MARGIN + (11 * target.loaded_size() + 9) // 10
        ram = memory._RAM(available, available, 64 * GIB)
        with (
            patch.object(torch.cuda, "device_count", return_value=1),
            patch.object(torch.cuda, "get_device_properties", return_value=Mock(uuid=card.uuid)),
            patch.object(torch.cuda, "device", return_value=nullcontext()),
            patch.object(memory, "_gpus", return_value=[card]),
            patch.object(memory, "_ram", return_value=ram),
            patch.object(cache, "RAM_CACHE_HEADROOM", MARGIN),
            patch.object(mm, "current_loaded_models", entries),
            patch.object(mm, "get_free_memory", return_value=4 * GIB),
            patch.object(mm, "soft_empty_cache"),
        ):
            memory.ManagedMemory(0, {}).prepare(waking=True, check=lambda: None)
        self.assertEqual([entry.model for entry in entries], [unknown, other])
        self.assertTrue(all(entry.currently_used for entry in entries))
        target.detach.assert_called_once()
        target.partially_unload.assert_not_called()
        unknown.detach.assert_not_called()
        other.detach.assert_not_called()
