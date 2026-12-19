"""Exercise the Bridge budget against the fixed ComfyUI model classes on CPU."""

import sys
import unittest
import weakref
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from basalt_bridge.integration.memory import ManagedMemory


def check_models(comfy):
    sys.path.insert(0, str(comfy))
    sys.argv = [sys.argv[0], "--cpu"]
    from comfy import options
    options.enable_args_parsing()
    from comfy import lora, model_management as manager, model_patcher, ops
    from comfy.clip_model import CLIPAttention
    from comfy.ldm.modules.diffusionmodules.model import Encoder
    from comfy.ldm.modules.diffusionmodules.openaimodel import ResBlock
    import torch

    cpu = torch.device("cpu")
    target = torch.device("cuda:0")
    other = torch.device("cuda:1")
    backup = namedtuple("Dimension", ("weight", "inplace_update"))

    def stock_entry(module, device=target, patcher_type=model_patcher.ModelPatcher):
        patcher = patcher_type(module, device, cpu)
        entry = manager.LoadedModel(patcher)
        entry.real_model = weakref.ref(module)
        entry.model_finalizer = weakref.finalize(module, lambda: None)
        # Report residency at the GPU boundary while using actual CPU parameter storage.
        module.model_loaded_weight_memory = patcher.model_size()
        return patcher, entry

    class StockModels(unittest.TestCase):
        def setUp(self):
            self.memory = ManagedMemory.__new__(ManagedMemory)
            self.memory._device = target
            self.memory._management = manager
            self.memory._patcher_types = (model_patcher.ModelPatcher, model_patcher.ModelPatcherDynamic)

        def test_standard_unet_clip_vae_and_actual_detach(self):
            entries = [
                stock_entry(ResBlock(32, 32, 0, device=cpu, operations=ops.manual_cast)),
                stock_entry(CLIPAttention(8, 2, torch.float32, cpu, ops.manual_cast)),
                stock_entry(Encoder(ch=32, out_ch=3, ch_mult=(1,), num_res_blocks=1, attn_resolutions=[],
                                    in_channels=3, resolution=8, z_channels=4)),
            ]
            foreign_patcher, foreign = stock_entry(torch.nn.Linear(3, 3), other)
            # Keep the test's Python owners alive just as cached workflow values keep patchers alive.
            all_loaded = [entry for _, entry in entries] + [foreign]
            self.assertIs(foreign.model, foreign_patcher)
            with (patch.object(manager, "current_loaded_models", all_loaded),
                  patch.object(manager, "get_free_memory", return_value=0),
                  patch.object(manager, "soft_empty_cache") as flush,
                  patch.object(manager, "DISABLE_SMART_MEMORY", False)):
                self.assertEqual(self.memory._models(), tuple(entry for _, entry in entries))
                for patcher, entry in entries:
                    with self.subTest(module=type(patcher.model).__name__):
                        candidate = self.memory._bound(entry)
                        self.assertGreaterEqual(candidate.ram, entry.model_memory())
                        self.assertGreater(candidate.resident, 0)
                        self.assertEqual(candidate.torch_storage, ())
                        keep = [item for item in all_loaded if item is not entry]
                        self.assertEqual(manager.free_memory(candidate.resident, target, keep_loaded=keep), [entry])
                        self.assertEqual(patcher.loaded_size(), 0)
                        self.assertIsNotNone(patcher.model)
                        self.assertTrue(all(weight.device == cpu for weight in patcher.model.parameters()))
                self.assertFalse(self.memory._models())
                self.assertEqual(all_loaded, [foreign])
                self.assertEqual(flush.call_count, len(entries))

        def test_stock_lora_backup_pin_and_shared_storage(self):
            module = ops.manual_cast.Linear(4, 4, bias=False, device=cpu, dtype=torch.float32)
            patcher, entry = stock_entry(module)
            storage = torch.ones((4, 4), device=cpu)
            module.weight = torch.nn.Parameter(storage)
            module.register_buffer("alias", storage[0])
            lora_weights = {"sample.lora_up.weight": torch.ones((4, 1)),
                            "sample.lora_down.weight": torch.ones((1, 4))}
            stock = lora.load_lora(lora_weights, {"sample": "weight"})
            self.assertEqual(patcher.add_patches(stock, 0.75), ["weight"])
            patcher.backup["weight"] = backup(storage.clone(), False)
            patcher.pinned.add("weight")  # Registration itself is native and is not called.
            module.model_offload_buffer_memory = 256
            candidate = self.memory._bound(entry)
            self.assertTrue(candidate.full_detach)
            self.assertGreaterEqual(candidate.ram, 3 * storage.untyped_storage().nbytes() + 2 * 16 + 256)
            with patch.object(manager, "unpin_memory", return_value=True):
                patcher.detach()
            self.assertTrue(torch.equal(module.weight, storage))
            self.assertEqual(patcher.loaded_size(), 0)
            self.assertFalse(patcher.pinned)
            self.assertEqual(len(patcher.patches["weight"]), 1)

            module.model_loaded_weight_memory = storage.nbytes
            other_patcher, other_entry = stock_entry(torch.nn.Linear(4, 4, bias=False), other)
            other_patcher.model.weight = torch.nn.Parameter(storage)
            with patch.object(manager, "current_loaded_models", [entry, other_entry]):
                self.assertTrue(self.memory._shared_module(entry))
            weight_patch, = patcher.patches["weight"]
            patcher.patches["weight"] = [weight_patch[:-1] + (lambda value: value,)]
            self.assertIsNone(self.memory._bound(entry))
            patcher.patches.clear()
            patcher.model_options["transformer_options"]["patches"] = {"unsafe": [object()]}
            self.assertIsNone(self.memory._bound(entry))

        def test_dynamic_patcher_residency_and_live_pin_boundary(self):
            module = ops.manual_cast.Linear(4, 4, bias=False, device=cpu, dtype=torch.float32)
            # No AIMDO native buffer on a CPU runner. Keep the upstream pin table and methods.
            with patch("comfy_aimdo.host_buffer.HostBuffer", return_value=SimpleNamespace(size=0)):
                patcher, entry = stock_entry(module, patcher_type=model_patcher.ModelPatcherDynamic)
            pins = module.dynamic_pins[target]
            buffers = Mock()
            buffers.loaded_size.return_value = 4096
            module.dynamic_vbars[target] = buffers
            patcher.acquire_prompt_ref()
            try:
                logical = self.memory._bound(entry)
                self.assertEqual(logical.extra_gpu, 4096)
                self.assertEqual(logical.resident, entry.model_loaded_memory())
                pins["patches-loaded"] = (SimpleNamespace(size=1024), *pins["patches-loaded"][1:])
                self.assertIsNone(self.memory._bound(entry))
            finally:
                patcher.release_prompt_ref()
            inactive = self.memory._bound(entry)
            self.assertGreaterEqual(inactive.ram, logical.ram + 1024)
            # Dirty host copies can take the writeback path and are kept.
            pins["patches-loaded"][1].append((SimpleNamespace(_pins={"patches-loaded": {"dirty": True}}), 0))
            self.assertIsNone(self.memory._bound(entry))
            pins["patches-loaded"][1].clear()
            module.dynamic_vbars.clear()

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(StockModels)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.exit(0 if check_models(Path(sys.argv[1]).resolve()) else 1)
