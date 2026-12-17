import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from basalt_bridge.integration.memory import GPU, ManagedMemory
from basalt_bridge.types import BasaltError


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.memory = ManagedMemory.__new__(ManagedMemory)
        self.memory.uuid = "gpu-00000000-0000-0000-0000-000000000000"
        self.memory._device = "cuda:1"
        self.memory._management = Mock()
        self.memory._management.torch.cuda.device.return_value = nullcontext()
        self.memory.wake_mib = 8_000
        self.card = GPU(1, self.memory.uuid, "0000:01:00.0", 16_000, 4_000)

    def test_r02_post_eviction_ram_shortfall_refuses_wake(self):
        with (
            patch.object(self.memory, "_card", side_effect=[self.card, GPU(1, self.memory.uuid, self.card.bus, 16_000, 12_000)]) as gpu,
            patch("basalt_bridge.integration.memory._ram_mib", side_effect=[12_000, 7_500]) as ram,
            self.assertLogs("basalt_bridge.integration.memory") as logs,
            self.assertRaisesRegex(BasaltError, "insufficient RAM after GPU preparation"),
        ):
            self.memory.prepare(waking=True)
        self.assertEqual(gpu.call_count, 2)
        self.assertEqual(ram.call_count, 2)
        self.memory._management.free_memory.assert_called_once_with(8_000 * 1024**2, "cuda:1")
        self.assertIn("vram_free_mib=12000 ram_available_mib=7500", logs.output[0])

    def test_r02_ram_check_before_any_eviction_kept(self):
        with patch.object(self.memory, "_card", return_value=self.card), patch(
            "basalt_bridge.integration.memory._ram_mib", return_value=7_999
        ), self.assertRaisesRegex(BasaltError, "before Load or Wake"):
            self.memory.prepare(waking=False)
        self.memory._management.free_memory.assert_not_called()

    def test_r02_post_eviction_vram_shortfall_refuses_wake(self):
        with patch.object(self.memory, "_card", return_value=self.card), patch(
            "basalt_bridge.integration.memory._ram_mib", side_effect=[10_000, 9_000]
        ) as ram, self.assertRaisesRegex(BasaltError, "insufficient confirmed free VRAM"):
            self.memory.prepare(waking=True)
        self.assertEqual(ram.call_count, 2)
