import unittest
import weakref
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from basalt_bridge.integration import memory
from basalt_bridge.integration.memory import GPU, ManagedMemory
from basalt_bridge.types import BasaltError, ErrorCode

GIB = 1024**3
MARGIN = 64 * GIB // 10


class RAMTests(unittest.TestCase):
    def test_headroom_distinguishes_disabled_from_explicit_zero(self):
        cache = SimpleNamespace(RAM_CACHE_HEADROOM=0, extra_ram_release_callback=None)
        args = SimpleNamespace(cache_ram=[])
        for total, expected in [(8, 2 * GIB), (64, MARGIN), (256, 10 * GIB)]:
            self.assertEqual(memory._headroom(cache, args, total * GIB), expected)
        args.cache_ram = [0.0]
        self.assertEqual(memory._headroom(cache, args, 64 * GIB), 0)
        args.cache_ram = [3.5, 32]
        self.assertEqual(memory._headroom(cache, args, 64 * GIB), 7 * GIB // 2)
        cache.extra_ram_release_callback = Mock()
        self.assertEqual(memory._headroom(cache, args, 64 * GIB), 0)
        cache.RAM_CACHE_HEADROOM = 12345
        self.assertEqual(memory._headroom(cache, args, 64 * GIB), 12345)

    def test_cgroup_parent_child_and_host_minimum_in_bytes(self):
        for v2 in (False, True):
            limit, current = (("memory.max", "memory.current") if v2 else
                              ("memory.limit_in_bytes", "memory.usage_in_bytes"))
            system = "cgroup2" if v2 else "cgroup"
            files = {
                "/proc/meminfo": "MemTotal: 65536 kB\nMemAvailable: 32768 kB\n",
                "/proc/self/cgroup": "0::/group/task" if v2 else "6:memory:/group/task",
                "/proc/self/mountinfo": f"1 2 0:1 / /cg rw - {system} none rw,memory\n",
                "/cg/" + limit: "max" if v2 else str(8 * GIB),
                "/cg/" + current: "1",
                "/cg/group/" + current: "17",
                "/cg/group/task/" + current: "29",
            }

            def read(path, *args, **kwargs):
                return StringIO(files[str(path)])

            with patch.object(Path, "open", read):
                for parent, child in [(500, 600), (500, 300), (GIB, GIB)]:
                    files["/cg/group/" + limit] = str(parent)
                    files["/cg/group/task/" + limit] = str(child)
                    ram = memory._ram()
                    self.assertEqual(ram.available, min(parent - 17, child - 29, 32768 * 1024))
                    self.assertEqual(ram.host, 32768 * 1024)
                files["/cg/group/" + limit] = "broken"
                with self.assertRaises(BasaltError):
                    memory._ram()


class Patcher(SimpleNamespace):
    """Support weak references like ComfyUI's ModelPatcher."""


class Entry:
    def __init__(self, loaded=GIB, total=GIB, device="cuda:1", offload="cpu"):
        self.device = device
        self.model = Patcher(offload_device=offload, model=object())
        self.model_loaded_memory = Mock(return_value=loaded)
        self.model_memory = Mock(return_value=total)
        self.is_dead = Mock(return_value=False)

    def model_offloaded_memory(self):
        return self.model_memory() - self.model_loaded_memory()


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.memory = ManagedMemory.__new__(ManagedMemory)
        self.memory.uuid = "gpu-00000000-0000-0000-0000-000000000000"
        self.memory._device = "cuda:1"
        self.memory._seen = set()
        self.mm = self.memory._management = Mock()
        self.mm.torch.cuda.device.return_value = nullcontext()
        self.entries = self.mm.current_loaded_models = []
        self.memory._args = SimpleNamespace(cache_ram=[])
        self.memory._cache = SimpleNamespace(RAM_CACHE_HEADROOM=MARGIN, extra_ram_release=Mock())
        self.release = self.memory._cache.extra_ram_release
        self.memory._system = Mock()
        self.memory._system.virtual_memory_available.return_value = 36 * GIB
        self.card = GPU(1, self.memory.uuid, "0000:01:00.0", 16_000, 4_000)
        self.memory._card = Mock(return_value=self.card)
        self.ram = memory._RAM(32 * GIB, 32 * GIB, 64 * GIB)
        ram = patch.object(memory, "_ram", side_effect=lambda: self.ram)
        ram.start()
        self.addCleanup(ram.stop)

    def prepare(self, waking=False, check=lambda: None):
        self.memory.prepare(waking=waking, check=check)

    def test_partial_40_gib_exact_byte_boundaries_and_fallback(self):
        for loaded, budget in [(12 * GIB, 12), (None, 40), (-1, 40), (True, 40), (1.25, 40)]:
            threshold = MARGIN + (11 * budget * GIB + 9) // 10
            for delta in [-1, 0]:
                with self.subTest(loaded=loaded, delta=delta):
                    entry = Entry(loaded, 40 * GIB)
                    self.entries[:] = [entry]
                    self.mm.free_memory.reset_mock()
                    self.release.reset_mock()
                    self.ram = memory._RAM(threshold + delta, threshold + delta, 64 * GIB)
                    self.prepare(waking=True)
                    self.assertEqual(self.mm.free_memory.call_count, int(delta == 0))
                    self.assertEqual(self.release.call_count, int(delta < 0))
                    if budget == 12:
                        entry.model_memory.assert_not_called()

    def test_only_matching_cpu_candidates_in_upstream_order_one_at_a_time(self):
        first, second = Entry(GIB, 4 * GIB), Entry()
        other, unknown, zero = Entry(device="cuda:0"), Entry(offload=None), Entry(0)
        shared = Entry()
        shared.model.model = other.model.model
        dead = Entry()
        dead.is_dead.return_value = True
        protected = [other, unknown, zero, shared, dead, Entry(offload="cuda:1")]
        self.entries[:] = [second, *protected, first]
        removed = []

        def evict(target, device, *, keep_loaded):
            self.assertEqual(device, "cuda:1")
            self.assertGreaterEqual(target, self.card.total * 1024**2 + GIB)
            selected, = [item for item in self.entries if item not in keep_loaded]
            removed.append(selected)
            self.entries.remove(selected)

        self.mm.free_memory.side_effect = evict
        self.prepare()
        self.assertEqual(removed, [first, second])
        self.assertEqual(self.entries, protected)
        for item in [other, unknown, shared, dead]:
            item.model_loaded_memory.assert_not_called()
        self.release.assert_not_called()

    def test_recovery_uses_comfy_baseline_and_remeasures_cgroup(self):
        entry = Entry(10, 40)
        self.entries.append(entry)
        self.ram = replace(self.ram, available=MARGIN + 4)

        def recover(*args, **kwargs):
            self.ram = replace(self.ram, available=MARGIN + 11)
            return 0

        self.release.side_effect = recover
        self.prepare()
        self.release.assert_called_once_with(36 * GIB + 7, free_active=False)
        self.mm.free_memory.assert_called_once()

    def test_recovery_does_not_evict_disappeared_entry_or_its_replacement(self):
        self.entries.append(Entry(12 * GIB, 40 * GIB))
        self.ram = replace(self.ram, available=MARGIN)

        def recover(*args, **kwargs):
            self.ram = replace(self.ram, available=32 * GIB)
            self.entries[:] = [Entry()]
            return 32 * GIB

        self.release.side_effect = recover
        self.prepare()
        self.release.assert_called_once()
        self.mm.free_memory.assert_not_called()

    def test_last_check_cannot_leave_new_models_unprotected(self):
        entry, newcomer = Entry(), Entry()
        self.entries.append(entry)

        def check():
            if entry.model_loaded_memory.called and newcomer not in self.entries:
                self.entries.append(newcomer)

        self.prepare(check=check)
        self.mm.free_memory.assert_called_once()
        self.assertEqual(self.mm.free_memory.call_args.kwargs["keep_loaded"], [newcomer])

    def test_recovery_replacing_patcher_in_same_wrapper_skips_it(self):
        entry, replacement = Entry(), Entry()
        self.entries.append(entry)
        self.ram = replace(self.ram, available=MARGIN)

        def recover(*args, **kwargs):
            self.ram = replace(self.ram, available=32 * GIB)
            entry.model = replacement.model

        self.release.side_effect = recover
        self.prepare()
        self.mm.free_memory.assert_not_called()

    def test_first_recovery_replacing_later_patcher_skips_later_candidate(self):
        first, later = Entry(GIB, 4 * GIB), Entry()
        self.entries[:] = [first, later]
        self.ram = replace(self.ram, available=MARGIN)
        original = later.model

        def recover(*args, **kwargs):
            self.ram = replace(self.ram, available=32 * GIB)
            later.model = Patcher(**vars(original))  # Equal values, distinct identity.
            later.model_loaded_memory.reset_mock()  # Ignore the initial priority query.

        self.release.side_effect = recover
        self.prepare()
        self.release.assert_called_once()
        self.mm.free_memory.assert_called_once()
        self.assertEqual(self.mm.free_memory.call_args.kwargs["keep_loaded"], [later])
        later.model_loaded_memory.assert_not_called()
        self.assertIsNot(later.model, original)

    def test_patcher_disappearing_during_previous_eviction_is_not_retained(self):
        first, later = Entry(GIB, 4 * GIB), Entry()
        self.entries[:] = [first, later]
        original = weakref.ref(later.model)
        collected = []

        def evict(*args, **kwargs):
            later.model = None
            collected.append(original() is None)

        self.mm.free_memory.side_effect = evict
        self.prepare()
        self.assertEqual(collected, [True])

    def test_last_check_replacing_patcher_skips_eviction(self):
        entry = Entry()
        self.entries.append(entry)

        def check():
            if entry.model_loaded_memory.called:
                entry.model = Entry().model

        self.prepare(check=check)
        self.mm.free_memory.assert_not_called()

    def test_insufficient_measured_ram_skips_to_smaller_no_progress_once(self):
        self.ram = replace(self.ram, available=MARGIN + 2 * GIB)
        large = [Entry(12 * GIB, 40 * GIB) for _ in range(2)]
        small = Entry()
        self.entries[:] = [*large, small]
        self.release.return_value = 64 * GIB
        self.mm.free_memory.return_value = [small]  # No actual change.
        self.prepare()
        self.release.assert_called_once()
        self.mm.free_memory.assert_called_once()
        self.assertEqual(self.mm.free_memory.call_args.kwargs["keep_loaded"], large)
        self.assertGreaterEqual(self.memory._card.call_count, 3)

    def test_size_failure_uses_total_or_skips_only_unknown(self):
        fallback, unknown = Entry(), Entry(None, None)
        fallback.model_loaded_memory.side_effect = RuntimeError
        unknown.model_memory.side_effect = RuntimeError
        self.entries[:] = [unknown, fallback]
        self.prepare()
        self.mm.free_memory.assert_called_once()
        self.assertEqual(self.mm.free_memory.call_args.kwargs["keep_loaded"], [unknown])

    def test_corrupt_inventory_and_eviction_failure_stop(self):
        for entries in [None, [object()], [Entry()] * 2]:
            self.mm.current_loaded_models = entries
            with self.assertRaises(BasaltError) as error:
                self.prepare()
            self.assertEqual(error.exception.code, ErrorCode.INCONSISTENT)
        self.mm.free_memory.assert_not_called()
        self.mm.current_loaded_models = [Entry(), Entry()]
        self.mm.free_memory.side_effect = RuntimeError("private detail")
        with self.assertRaisesRegex(BasaltError, "eviction failed"):
            self.prepare()
        self.mm.free_memory.assert_called_once()

    def test_interrupt_during_cache_recovery_prevents_eviction(self):
        self.entries.append(Entry())
        self.ram = replace(self.ram, available=MARGIN)

        def check():
            if self.release.called:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.prepare(check=check)
        self.mm.free_memory.assert_not_called()

    def test_r02_post_eviction_ram_shortfall_refuses_wake(self):
        self.entries.append(Entry())

        def consume(*args, **kwargs):
            self.ram = replace(self.ram, available=MARGIN - 1)

        self.mm.free_memory.side_effect = consume
        with self.assertRaisesRegex(BasaltError, "insufficient RAM after GPU preparation"):
            self.prepare(waking=True)
        self.mm.free_memory.assert_called_once()

    def test_r02_ram_check_before_any_eviction_kept(self):
        self.entries.append(Entry())
        self.ram = replace(self.ram, available=MARGIN - 1)
        self.release.side_effect = RuntimeError
        with self.assertRaisesRegex(BasaltError, "before Load or Wake"):
            self.prepare()
        self.mm.free_memory.assert_not_called()

    def test_r02_post_eviction_vram_shortfall_refuses_wake(self):
        self.memory._card.side_effect = [self.card, replace(self.card, free=511)]
        with self.assertRaisesRegex(BasaltError, "insufficient confirmed free VRAM"):
            self.prepare(waking=True)

    def test_unmeasured_wake_and_external_graphics_do_not_require_attribution(self):
        self.memory._card.return_value = replace(self.card, free=512)
        self.prepare(waking=True)
        with (patch.object(memory, "_session_pids", return_value={10}),
              patch.object(memory, "_smi", return_value=[("12", self.card.uuid, "9000")])):
            self.assertTrue(self.memory.released(10, 0))

    def test_sleep_uses_host_floor_or_stricter_cgroup_bound(self):
        self.memory.used = Mock(return_value=12 * 1024)
        for host, available, expected in [(MARGIN - 1, MARGIN - 1, False), (MARGIN, MARGIN, True),
                                          (32 * GIB, MARGIN + 12 * GIB - 1, False),
                                          (32 * GIB, MARGIN + 12 * GIB, True)]:
            self.ram = memory._RAM(host, available, 64 * GIB)
            self.assertEqual(self.memory.can_sleep(10), expected)
