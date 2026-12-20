import dataclasses
import os
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from basalt_bridge.integration import memory, memory_observation
from basalt_bridge.integration.memory_observation import GPURow, GPUUsage, NVMLObservationError, RAM, read_ram
from basalt_bridge.integration.planning import Estimate, Qualification
from basalt_bridge.integration.process import LaunchPlan
from basalt_bridge.types import BasaltError, ErrorCode


GIB = 1024**3


def gib(value):
    return int(value * GIB)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.memory = memory.ManagedMemory.__new__(memory.ManagedMemory)
        self.memory.uuid = "gpu-test"
        self.memory._device = "cuda:1"
        self.memory._cuda = Mock()
        self.memory._cuda.device.return_value = nullcontext()
        self.memory._cuda.get_allocator_backend.return_value = "cudaMallocAsync"
        self.comfy = self.memory._management = Mock()
        self.comfy.current_loaded_models = []
        self.comfy.get_free_memory.return_value = 16 * GIB
        self.memory._epoch = ("boot", "driver", "gpu-test", "bus", 16 * GIB, 91)
        self.memory._plan = "sample"
        self.memory._floor = gib(8)
        self.memory._native_reserve = gib(2)
        self.memory._min_free_vram = 0
        self.memory._seen = {}
        self.memory._saved_vram = None
        self.key = (self.memory._plan, self.memory._epoch, ())
        self.memory._history = {(self.key, False): (gib(4), gib(12))}
        self.ram = RAM(gib(16), (), (), False)
        self.gpu = GPUUsage(gib(16), gib(14), gib(2), ())
        self.allocator = (0, 0)
        self.bounds = {}
        self.models = []
        self.mock(memory, "read_ram", side_effect=lambda _: self.ram)
        self.mock(memory, "_allocator", side_effect=lambda *_: self.allocator)
        self.mock(self.memory, "_snapshot", side_effect=lambda: self.gpu)
        self.mock(self.memory, "_verify_binding")
        self.mock(self.memory, "_track")
        self.guard = self.mock(self.memory, "_verify_native")
        self.reclaim = self.mock(self.memory, "_old_ram")
        self.mock(self.memory, "_models", side_effect=lambda: tuple(self.models))
        self.mock(self.memory, "_bound", side_effect=lambda entry: self.bounds.get(id(entry)))
        self.mock(self.memory, "_shared_module", return_value=False)

    def mock(self, owner, name, **options):
        replacement = patch.object(owner, name, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def prepare(self, *, waking=False, leader=52, deadline=None, check=lambda: None, admission=None):
        self.memory.prepare(waking=waking, leader=leader, deadline=deadline or time.monotonic() + 1,
                            check=check, admission=admission)

    def headroom(self, ram):
        self.ram = dataclasses.replace(self.ram, available=gib(ram))

    def capacity(self, free, *, rows=(), used=None):
        self.gpu = GPUUsage(gib(16), gib(free), gib(16 - free if used is None else used), rows)

    def candidate(self, *, other=False):
        entry = Mock()
        entry.model_offloaded_memory.return_value = 0
        entry.model_memory.return_value = gib(4)
        self.comfy.current_loaded_models.append(entry)
        if not other:
            self.models.append(entry)
            self.bounds[id(entry)] = memory._Candidate(entry, gib(4), gib(5), ((50, gib(4)),), 0)
        return entry

    def detach(self, ram=13, free=12, *, used=None):
        self.models.clear()
        self.headroom(ram)
        self.capacity(free, used=used)
        self.allocator = (0, 0)

    def first(self):
        self.memory._history.clear()
        self.capacity(16)

    def first_with_model(self):
        self.first()
        entry = self.candidate()
        self.allocator = (gib(4), gib(4))
        self.capacity(12, rows=(GPURow(os.getpid(), 91, gib(4), True, False),))
        return entry

    def test_b01_four_quadrants(self):
        for ram, free, order in [(16, 14, []), (10, 14, ["ram"]),
                                 (18, 10, ["gpu"]), (10, 10, ["ram", "gpu"])]:
            with self.subTest(ram=ram, free=free):
                calls = []
                self.models.clear()
                self.candidate()
                self.headroom(ram)
                self.capacity(free)

                def recover(target, observation):
                    calls.append("ram")
                    self.assertEqual(target, gib(17 if "gpu" in order else 12))
                    self.assertEqual(observation.available, gib(ram))
                    self.headroom(18)

                def evict(*args, **kwargs):
                    calls.append("gpu")
                    self.detach()

                self.reclaim.side_effect = recover
                self.comfy.free_memory.side_effect = evict
                self.prepare()
                self.assertEqual(calls, order)

    def test_b01_post_eviction_requires_measured_ram_and_gpu(self):
        for ram, free, code in [(11, 12, ErrorCode.RAM), (13, 11, ErrorCode.VRAM)]:
            with self.subTest(ram=ram, free=free):
                self.candidate()
                self.headroom(17)
                self.capacity(10)
                self.reclaim.reset_mock()
                self.comfy.free_memory.side_effect = lambda *args, **kwargs: self.detach(ram, free)
                with self.assertRaises(BasaltError) as error:
                    self.prepare()
                self.assertIs(error.exception.code, code)
                self.assertIsNone(self.memory._load_base)

    def test_b01_observation_failure_and_pressure_never_evict(self):
        memory.read_ram.side_effect = [self.ram, dataclasses.replace(self.ram, pressured=True)]
        with self.assertRaisesRegex(BasaltError, "pressure increased"):
            self.prepare()
        self.comfy.free_memory.assert_not_called()
        memory.read_ram.side_effect = BasaltError(ErrorCode.RAM, "RAM observation missing")
        with self.assertRaisesRegex(BasaltError, "observation missing"):
            self.prepare()

    def test_r05_idle_and_first_managed_candidate(self):
        self.first()
        self.prepare()
        self.assertEqual(self.memory._load_base[2].free, gib(16))
        self.comfy.free_memory.assert_not_called()

        self.first_with_model()
        other = self.candidate(other=True)
        self.comfy.free_memory.side_effect = lambda *args, **kwargs: self.detach(11, 16)
        self.prepare()
        self.comfy.free_memory.assert_called_once_with(gib(20), "cuda:1", keep_loaded=[other],
                                                      for_dynamic=False, pins_required=0)
        self.assertEqual(self.memory._load_base[2].free, gib(16))
        self.reclaim.assert_not_called()

    def test_r05_full_ram_budget_and_actual_detach_required(self):
        self.first_with_model()
        self.headroom(14)
        with self.assertRaisesRegex(BasaltError, "Insufficient RAM"):
            self.prepare()
        self.reclaim.assert_called_once_with(gib(15), self.ram)
        self.comfy.free_memory.assert_not_called()
        self.headroom(16)
        with self.assertRaisesRegex(BasaltError, "still has GPU residency"):
            self.prepare()
        self.comfy.free_memory.assert_called_once()

    def test_r05_unknown_owners_missing_gpu_or_live_tensor_refuse(self):
        entry = self.first_with_model()
        observed = self.gpu
        self.gpu = dataclasses.replace(observed, rows=observed.rows + (GPURow(888, 9, 1, True, False),))
        with self.assertRaisesRegex(BasaltError, "unknown process"):
            self.prepare()
        self.gpu = observed
        self.allocator = (gib(4) + 1, gib(4) + 1)
        with self.assertRaisesRegex(BasaltError, "outside eligible"):
            self.prepare()
        self.allocator = (gib(4), gib(4))
        self.bounds.pop(id(entry))
        with self.assertRaisesRegex(BasaltError, "no safe"):
            self.prepare()
        self.memory._snapshot.side_effect = BasaltError(ErrorCode.VRAM, "observation missing")
        with self.assertRaisesRegex(BasaltError, "observation missing"):
            self.prepare()
        self.comfy.free_memory.assert_not_called()

    def test_r05_context_evidence_and_byte_variation(self):
        self.first()
        known = GPURow(os.getpid(), 91, gib(1), True, False)
        display = GPURow(454, 30, gib(0.5), False, True)
        owned = GPURow(52, 32, 0, True, False)
        self.memory._seen[52] = 32
        first = GPUUsage(gib(16), gib(14), known.used + display.used, (known, display, owned))
        second = dataclasses.replace(first, free=first.free - 65536, used=first.used + 65536,
                                     rows=(known, dataclasses.replace(display, used=display.used + 65536), owned))
        self.mock(memory, "display_process", side_effect=lambda row: row.pid == display.pid and not row.compute)
        self.memory._snapshot.side_effect = [first, second]
        with patch.dict(memory._STARTUP_CONTEXTS, {self.memory._epoch: known.used}):
            self.prepare()
            self.assertEqual(self.memory._load_base[2].free, second.free)
            for bad in (dataclasses.replace(known, used=known.used + 1), dataclasses.replace(known, started=92),
                        dataclasses.replace(owned, used=1), dataclasses.replace(display, compute=True)):
                with self.subTest(bad=bad):
                    rows = tuple(bad if row.pid == bad.pid else row for row in first.rows)
                    self.memory._snapshot.side_effect = [dataclasses.replace(first, rows=rows)]
                    with self.assertRaises(BasaltError):
                        self.prepare()
            # A changed identity breaks one observation window even if both snapshots are individually attributable.
            change = dataclasses.replace(second, rows=(known, dataclasses.replace(display, started=31,
                                                                                used=display.used + 65536), owned))
            self.memory._snapshot.side_effect = [first, change]
            with self.assertRaisesRegex(BasaltError, "identity changed"):
                self.prepare()
        self.memory._snapshot.side_effect = [first]
        with self.assertRaisesRegex(BasaltError, "Cannot attribute"):
            self.prepare()
        self.comfy.free_memory.assert_not_called()

    def test_r05_first_wake_keeps_cold_and_saved_budget(self):
        self.memory._saved_vram = gib(13)
        self.headroom(11)
        self.capacity(16, used=0)
        with self.assertRaisesRegex(BasaltError, "Insufficient RAM"):
            self.prepare(waking=True)
        self.reclaim.assert_called_once_with(gib(12), self.ram)
        self.headroom(12)
        self.prepare(waking=True)
        self.guard.assert_called()
        self.memory._history[(self.key, True)] = (gib(2), gib(10))
        _, required, target, unknown = self.memory._requirements(self.ram, True)
        self.assertEqual((required, target, unknown), (gib(12), gib(13), False))
        self.memory._history.clear()
        _, required, target, unknown = self.memory._requirements(self.ram, True)
        self.assertEqual((required, target, unknown), (gib(10), gib(13), True))
        self.memory._saved_vram = None
        with self.assertRaisesRegex(BasaltError, "saved Managed GPU state"):
            self.prepare(waking=True)

    def test_r05_cancel_or_deadline_after_detach_discards_admission(self):
        self.first_with_model()
        self.comfy.free_memory.side_effect = lambda *args, **kwargs: self.detach(11, 16)

        def check():
            if self.comfy.free_memory.called:
                raise BasaltError(ErrorCode.CANCELLED, "fixture cancellation")

        with self.assertRaisesRegex(BasaltError, "fixture cancellation"):
            self.prepare(check=check)
        self.assertIsNone(self.memory._load_base)
        with self.assertRaisesRegex(BasaltError, "exceeded its deadline"):
            self.prepare(deadline=time.monotonic() - 1)

    def test_b01_dispatch_rechecks_required_ram_and_owners(self):
        used = self.mock(self.memory, "used", return_value=0)
        self.prepare()
        self.headroom(11)
        with self.assertRaisesRegex(BasaltError, "changed before"):
            self.memory.confirm_admission(52)
        self.assertFalse(self.memory._load_confirmed)
        self.headroom(13)
        used.return_value = 1
        with self.assertRaisesRegex(BasaltError, "still occupied"):
            self.memory.confirm_admission(52)
        used.return_value = 0
        self.memory.confirm_admission(52)
        self.assertTrue(self.memory._load_confirmed)

    def test_b4b_r05_native_allocator_addresses_and_async_totals(self):
        inventory = [memory._Candidate(None, 100, 200, ((50, 70),), 0)]
        self.memory._device = SimpleNamespace(index=1)
        self.assertTrue(self.memory._allocator_proves(70, inventory))
        self.assertFalse(self.memory._allocator_proves(71, inventory))
        self.memory._cuda.memory_snapshot.assert_not_called()

        self.memory._cuda.get_allocator_backend.return_value = "native"
        block = {"state": "active_allocated", "address": 50, "requested_size": 70, "size": 128}
        other = {"state": "active_allocated", "address": 500, "requested_size": 70, "size": 128}
        self.memory._cuda.memory_snapshot.return_value = [{"device": 0, "blocks": [other]},
                                                           {"device": 1, "blocks": [block]}]
        self.assertTrue(self.memory._allocator_proves(128, inventory))
        block["state"] = "active_awaiting_free"
        self.assertFalse(self.memory._allocator_proves(128, inventory))
        block["state"], block["address"] = "active_allocated", 51
        self.assertFalse(self.memory._allocator_proves(128, inventory))

    def test_b4b_r01_mixed_nodes_can_use_fully_attributed_live_observation(self):
        self.first()
        self.prepare()
        self.first_with_model()
        self.comfy.free_memory.side_effect = lambda *args, **kwargs: self.detach(11, 16)
        with patch.dict(memory._STARTUP_CONTEXTS, clear=True):
            self.prepare()
            self.comfy.free_memory.assert_called_once()
            self.first_with_model()
            # The same evidence with an unexplained byte fails despite being the same PID.
            row, = self.gpu.rows
            self.gpu = dataclasses.replace(self.gpu, used=row.used + 1, rows=(dataclasses.replace(row, used=row.used + 1),))
            with self.assertRaisesRegex(BasaltError, "Cannot attribute"):
                self.prepare()
            self.comfy.free_memory.assert_called_once()

    def test_b4b_r02_cached_recovery_limit_and_upstream_guard(self):
        self.headroom(10)
        self.reclaim.side_effect = lambda *args: self.headroom(13)
        admission = memory.Admission()
        self.prepare(leader=None, admission=admission)
        self.headroom(11)
        with self.assertRaisesRegex(BasaltError, "Insufficient RAM"):
            self.prepare(admission=admission)
        self.reclaim.assert_called_once()
        self.memory._min_free_vram = gib(15)
        self.assertEqual(self.memory._requirements(self.ram, False)[2], gib(15))
        self.memory._min_free_vram = gib(17)
        with self.assertRaisesRegex(BasaltError, "physical GPU capacity"):
            self.prepare()
        self.comfy.free_memory.assert_not_called()
        self.reclaim.assert_called_once()

    def test_b4b_r02_native_guard_needs_positive_config_and_flag(self):
        self.memory._native_verified = False
        query = self.mock(self.memory, "_native_query", return_value=b"--ram-reserve-mib")
        native = memory.ManagedMemory._verify_native
        self.memory._native_reserve = 0
        with self.assertRaisesRegex(BasaltError, "positive native"):
            native(self.memory, 50)
        self.memory._native_reserve = gib(2)
        query.return_value = b"--other"
        with self.assertRaisesRegex(BasaltError, "positive native"):
            native(self.memory, 50)
        query.return_value = b"--ram-reserve-mib"
        native(self.memory, 50)
        self.assertTrue(self.memory._native_verified)

    def test_b4b_r04_revised_scope_cannot_reuse_calibration(self):
        self.ram = dataclasses.replace(self.ram, limits=(("group", "2048", "max"),))
        self.assertTrue(self.memory._requirements(self.ram, False)[3])
        self.memory._history[((self.memory._plan, self.memory._epoch, self.ram.limits), False)] = (gib(4), gib(12))
        self.assertFalse(self.memory._requirements(self.ram, False)[3])
        admission = memory.Admission()
        self.prepare(leader=None, admission=admission)
        self.ram = dataclasses.replace(self.ram, limits=(("group", "2048", 2024),))
        with self.assertRaisesRegex(BasaltError, "limits or pressure changed"):
            self.prepare(admission=admission)
        self.assertTrue(self.memory._requirements(self.ram, False)[3])

    def qualify(self):
        plan = LaunchPlan(Path("/fixture"), Path("/fixture/basalt"), Path("/fixture/python"), 2000, "sample",
                          "{}", (), ())
        self.memory._plan = plan
        self.key = (plan, self.memory._epoch, self.ram.limits)
        self.memory._history.clear()
        self.memory._topology = (1,)
        self.memory._card_at_start = memory.GPU(0, self.memory.uuid, "bus", gib(16), gib(12))
        self.memory._qualification = Qualification(plan, self.memory._epoch, (), (), gib(2), gib(1), gib(4), gib(10))
        self.mock(memory, "profile_identity", return_value=())
        self.mock(memory, "command_for")
        self.mock(self.memory, "used", return_value=0)
        return self.mock(memory, "run_probe", return_value=Estimate(gib(10), gib(3), gib(12)))

    def test_r01b_one_plan_before_spawn_and_dispatch_no_calibration(self):
        probe = self.qualify()
        self.capacity(13, rows=(GPURow(777, 11, gib(3), True, False),))
        admission = memory.Admission()
        self.prepare(leader=None, admission=admission)
        self.prepare(admission=admission)
        self.memory.confirm_admission(52)
        self.memory.remember_load()
        probe.assert_called_once()
        self.assertEqual(self.memory._history, {})
        self.comfy.free_memory.assert_not_called()
        self.capacity(12)
        with self.assertRaisesRegex(BasaltError, "GPU observations have expired"):
            self.memory.confirm_admission(52)

    def test_r01b_no_probe_for_history_or_unqualified_launch(self):
        probe = self.qualify()
        self.memory._history[(self.key, False)] = (gib(4), gib(10))
        self.prepare()
        self.memory._history.clear()
        self.memory._qualification = None
        self.first()
        self.prepare()
        probe.assert_not_called()

    def test_r01b_probe_needs_its_own_capacity_and_plan_needs_load_capacity(self):
        probe = self.qualify()
        self.headroom(9)
        with self.assertRaisesRegex(BasaltError, "RAM for the native memory probe"):
            self.prepare()
        self.headroom(16)
        self.capacity(0)
        with self.assertRaisesRegex(BasaltError, "VRAM for the native memory probe"):
            self.prepare()
        probe.assert_not_called()
        self.capacity(13)
        self.headroom(11)
        with self.assertRaisesRegex(BasaltError, "Insufficient RAM after"):
            self.prepare()
        probe.assert_called_once()

    def test_r01b_cold_budget_and_saved_wake_vram(self):
        probe = self.qualify()
        self.memory._saved_vram = gib(14)
        self.capacity(13)
        with self.assertRaisesRegex(BasaltError, "Insufficient confirmed free VRAM"):
            self.prepare(waking=True)
        self.capacity(14)
        self.prepare(waking=True)
        self.assertEqual(self.memory._load_requirements[:2], (gib(12), gib(14)))
        self.assertEqual(probe.call_count, 2)

    def test_r01b_only_normal_unsupported_uses_idle_guard(self):
        probe = self.qualify()
        probe.return_value = None
        self.capacity(16)
        self.prepare()
        self.assertTrue(self.memory._load_requirements[2])
        probe.side_effect = BasaltError(ErrorCode.RESPONSE, "malformed plan")
        with self.assertRaisesRegex(BasaltError, "malformed plan"):
            self.prepare()

    def test_b04_flush_is_separate_from_candidate_eviction(self):
        self.capacity(10)
        self.allocator = (gib(2), gib(6))
        self.comfy.soft_empty_cache.side_effect = lambda: self.capacity(13)
        self.candidate()
        self.candidate(other=True)
        self.prepare()
        self.comfy.soft_empty_cache.assert_called_once_with()
        self.comfy.free_memory.assert_not_called()

    def test_b01_only_active_standard_callback_with_inactive_only_budget(self):
        class RAMPressureCache:
            def ram_release(self, required, free_active):
                raise AssertionError("test calls the upstream public hook")

        release = Mock(return_value=gib(1))
        standard = RAMPressureCache()
        manager = SimpleNamespace(extra_ram_release_callback=standard.ram_release, extra_ram_release=release)
        comfy = SimpleNamespace(memory_management=manager,
                               system_memory=SimpleNamespace(virtual_memory_available=lambda: gib(13)))
        caching = SimpleNamespace(RAMPressureCache=RAMPressureCache)
        protected = self.mock(self.memory, "_other_devices_idle", return_value=True)
        self.headroom(10)
        with patch.dict(sys.modules, {"comfy": comfy, "comfy_execution.caching": caching}):
            memory.ManagedMemory._old_ram(self.memory, gib(12), self.ram)
            release.assert_called_once_with(gib(15), free_active=False)
            protected.return_value = False
            memory.ManagedMemory._old_ram(self.memory, gib(12), self.ram)
            protected.return_value = True
            manager.extra_ram_release_callback = Mock()
            memory.ManagedMemory._old_ram(self.memory, gib(12), self.ram)
            release.assert_called_once()

    def test_b04_no_unscoped_old_ram_release_with_other_gpu_live(self):
        self.memory._devices = {0: "other", 1: "gpu-test"}
        self.allocator = (500, 500)
        self.assertFalse(self.memory._other_devices_idle())


class LinuxObservationTests(unittest.TestCase):
    def test_b01_v1_and_v2_parent_and_child_limits(self):
        for v2 in (False, True):
            with self.subTest(v2=v2), tempfile.TemporaryDirectory() as directory:
                local = Path(directory)
                proc, mount = local / "proc", local / "group"
                (proc / "self/ns").mkdir(parents=True)
                (proc / "self/ns/cgroup").symlink_to("cgroup:[4026531835]")
                (proc / "52").mkdir()
                (proc / "meminfo").write_text("MemAvailable: 41943040 kB\n")
                system = "cgroup2 none rw" if v2 else "cgroup none rw,memory"
                (proc / "self/mountinfo").write_text(f"1 2 0:2 / {mount} rw - {system}\n")
                prefix = "0::" if v2 else "2:memory:"
                for member, path in (("self", "/parent/comfy"), ("52", "/parent/child")):
                    (proc / member / "cgroup").write_text(prefix + path + "\n")
                for group, limit, used in [(mount, 60, 5), (mount / "parent", 24, 14),
                                           (mount / "parent/comfy", 25, 9), (mount / "parent/child", 8, 2)]:
                    group.mkdir()
                    if v2:
                        files = {"memory.max": str(gib(limit)), "memory.current": str(gib(used)),
                                 "memory.high": "max", "memory.events": "high 0\nmax 0\noom 0\noom_kill 0\n"}
                    else:
                        files = {"memory.limit_in_bytes": str(gib(limit)), "memory.usage_in_bytes": str(gib(used)),
                                 "memory.oom_control": "under_oom 0\n", "memory.failcnt": "0"}
                    for name, value in files.items():
                        (group / name).write_text(value)
                self.assertEqual(read_ram(proc=proc).available, gib(10))
                scoped = read_ram(52, proc)
                self.assertEqual(scoped.available, gib(6))
                marker = "memory.events" if v2 else "memory.failcnt"
                (mount / "parent/child" / marker).write_text("high 1\nmax 0\noom 0\noom_kill 0\n" if v2 else "1")
                self.assertTrue(read_ram(52, proc).changed_pressure(scoped))
                (proc / "self/mountinfo").write_text(f"1 2 0:2 /parent {mount} rw - {system}\n")
                with self.assertRaisesRegex(BasaltError, "cgroup limits"):
                    read_ram(52, proc)

    def test_b4b_r04_root_mount_with_hidden_namespace_and_missing_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            proc, mount = local / "proc", local / "group"
            (proc / "self/ns").mkdir(parents=True)
            namespace = proc / "self/ns/cgroup"
            namespace.symlink_to("cgroup:[4026532299]")
            mount.mkdir()
            (proc / "meminfo").write_text("MemAvailable: 41943040 kB\n")
            (proc / "self/mountinfo").write_text(f"1 2 0:2 / {mount} rw - cgroup2 none rw\n")
            (proc / "self/cgroup").write_text("0::/\n")
            (mount / "cgroup.controllers").write_text("memory")
            with self.assertRaisesRegex(BasaltError, "cgroup limits"):
                read_ram(proc=proc)
            namespace.unlink()
            namespace.symlink_to("cgroup:[4026531835]")
            self.assertEqual(read_ram(proc=proc).available, gib(40))
            # An enabled controller below the root must expose its memory files.
            child = mount / "child"
            child.mkdir()
            (proc / "self/cgroup").write_text("0::/child\n")
            (child / "cgroup.controllers").write_text("")
            (mount / "cgroup.subtree_control").write_text("memory")
            with self.assertRaisesRegex(BasaltError, "cgroup limits"):
                read_ram(proc=proc)
            (mount / "cgroup.subtree_control").write_text("")
            self.assertEqual(read_ram(proc=proc).available, gib(40))

    def test_b03_pid_reuse_cannot_be_adopted(self):
        managed = memory.ManagedMemory.__new__(memory.ManagedMemory)
        managed._leader = (52, 11)
        managed._seen = {52: 11, 55: 22}
        with patch.object(memory, "_pid_start", return_value=99), patch.object(memory, "_session_pids") as pids:
            managed._track(52)
            pids.assert_not_called()
            self.assertEqual(managed._seen, {52: 11, 55: 22})
            with self.assertRaisesRegex(BasaltError, "different process generation"):
                managed._track(56)

    def test_b4b_r01_startup_capture_checks_executable_extensions_and_identity(self):
        cuda = Mock()
        cuda.is_initialized.return_value = True
        cuda.current_device.return_value = 0
        cuda.memory_stats.return_value = {"active_bytes.all.current": 0, "reserved_bytes.all.current": 0}
        cuda.get_allocator_backend.return_value = "native"
        args = SimpleNamespace(enable_manager=False, disable_all_custom_nodes=False, whitelist_custom_nodes=[])
        comfy = SimpleNamespace(model_management=SimpleNamespace(current_loaded_models=[]))
        sensor = Mock()
        uuid = "gpu-fixture"
        pid = os.getpid()
        scope = (None, None, None, None, pid, 21)
        sensor.snapshot.return_value = GPUUsage(1000, 800, 200, (GPURow(pid, 21, 200, True, False),))
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(sys.modules, {"comfy": comfy, "comfy.cli_args": SimpleNamespace(args=args),
                                       "torch": SimpleNamespace(cuda=cuda)}),
              patch.object(memory, "_gpus", return_value=(memory.GPU(0, uuid, "b", 1, 0),)),
              patch.object(memory, "_torch_uuid", return_value=uuid),
              patch.object(memory, "_gpu_key", return_value=scope),
              patch.object(memory, "NVIDIA", return_value=sensor),
              patch.dict(memory._STARTUP_CONTEXTS, clear=True)):
            path = Path(directory)
            extension, installed = path / "ours", path / "installed"
            extension.mkdir()
            installed.mkdir()
            (installed / "README.md").write_text("This directory executes no code.")
            memory.record_startup_contexts(extension, [path])
            self.assertEqual(memory._STARTUP_CONTEXTS, {scope: 200})

            memory._STARTUP_CONTEXTS.clear()
            sensor.snapshot.reset_mock()
            (installed / "__init__.py").write_text("pass")
            memory.record_startup_contexts(extension, [path])
            sensor.snapshot.assert_not_called()
            self.assertEqual(memory._STARTUP_CONTEXTS, {})

            args.disable_all_custom_nodes = True
            sensor.snapshot.return_value = GPUUsage(1000, 800, 200, (GPURow(pid, 22, 200, True, False),))
            memory.record_startup_contexts(extension, [path])
            self.assertEqual(memory._STARTUP_CONTEXTS, {})
            cuda.is_initialized.return_value = False
            cuda.current_device.reset_mock()
            memory.record_startup_contexts(extension, [path])
            cuda.current_device.assert_not_called()

    @staticmethod
    def _nvml(total, free, used, reserved, *, response_uuid=None, failure=None):
        uuid = "gpu-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        driver = memory.NVIDIA.__new__(memory.NVIDIA)

        def dispatch(name, *arguments):
            if failure and name == failure[0]:
                return failure[1]
            if name == "nvmlDeviceGetMemoryInfo_v2":
                mem = arguments[1]._obj
                mem.total, mem.free, mem.used, mem.reserved = total, free, used, reserved
            if name == "nvmlDeviceGetUUID":
                arguments[1].value = response_uuid or ("GPU-" + uuid[4:]).encode()
            return 0

        driver.call = Mock(side_effect=dispatch)
        return driver, uuid

    def test_nvml_normalizes_official_and_gentoo_readings_to_same_usage(self):
        total, free, reserve = 17_094_934_528, 16_111_960_064, 430_374_912
        charge = 552_599_552
        for raw_used in (charge + reserve, charge):
            driver, uuid = self._nvml(total, free, raw_used, reserve)
            with self.subTest(raw_used=raw_used), patch.object(driver, "_read_rows", return_value=()):
                # Admission receives the reported free, with no reserve credited to it.
                expected = GPUUsage(total, free, charge, ())
                self.assertEqual(driver.snapshot(uuid), expected)
                self.assertEqual(expected.total - expected.free - expected.used, reserve)
                driver.call.assert_called_with("nvmlShutdown")

    def test_nvml_zero_reserve_uses_the_same_reading(self):
        for raw_used in (0, 80):
            driver, uuid = self._nvml(110, 110 - raw_used, raw_used, 0)
            with self.subTest(raw_used=raw_used), patch.object(driver, "_read_rows", return_value=()):
                self.assertEqual(driver.snapshot(uuid), GPUUsage(110, 110 - raw_used, raw_used, ()))

    def test_nvml_refuses_invalid_accounting_even_with_a_successful_api_status(self):
        cases = (
            (110, 30, 75, 10),  # Neither accounting convention matches.
            (110, 30, 80, 81),  # Normalized usage would be negative.
            (110, 112, 0, 0),  # Free exceeds physical capacity.
            (110, 30, 111, 10),  # Used exceeds physical capacity.
            (0, 0, 0, 0),  # No observed capacity.
        )
        for counts in cases:
            driver, uuid = self._nvml(*counts)
            with (self.subTest(counts=counts), patch.object(driver, "_read_rows", return_value=()),
                  self.assertRaises(NVMLObservationError) as invalid):
                driver.snapshot(uuid)
            self.assertEqual(invalid.exception.reason, "memory_accounting")
            self.assertEqual(invalid.exception.counts, dict(zip(("total", "free", "used", "reserved"), counts)))

    def test_nvml_distinguishes_api_failure_uuid_mismatch_and_unknown_processes(self):
        cases = (
            ({"failure": ("nvmlDeviceGetMemoryInfo_v2", 13)}, "api_failure", "nvmlDeviceGetMemoryInfo_v2", 13),
            ({"failure": ("nvmlDeviceGetUUID", 15)}, "api_failure", "nvmlDeviceGetUUID", 15),
            ({"response_uuid": b"GPU-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"}, "uuid_mismatch", "nvmlDeviceGetUUID", None),
        )
        for options, reason, api, status in cases:
            driver, uuid = self._nvml(110, 30, 80, 10, **options)
            with (self.subTest(options=options), patch.object(driver, "_read_rows", return_value=()),
                  self.assertRaises(NVMLObservationError) as unknown):
                driver.snapshot(uuid)
            self.assertEqual((unknown.exception.reason, unknown.exception.api, unknown.exception.status),
                             (reason, api, status))
        driver, uuid = self._nvml(110, 30, 80, 10, failure=("nvmlDeviceGetComputeRunningProcesses_v3", 4))
        with self.assertRaises(NVMLObservationError) as unknown:
            driver.snapshot(uuid)
        self.assertEqual(unknown.exception.reason, "process_observation")
        self.assertEqual(unknown.exception.api, "nvmlDeviceGetComputeRunningProcesses_v3")
        self.assertEqual(unknown.exception.status, 4)
        with (patch.object(driver, "_rows", side_effect=[{7: 70}, {}]),
              patch.object(memory_observation, "_process_stat", side_effect=PermissionError),
              self.assertRaises(NVMLObservationError) as unknown):
            driver.snapshot(uuid)
        self.assertEqual(unknown.exception.reason, "process_observation")

    def test_nvml_snapshot_retries_changed_rows(self):
        driver, uuid = self._nvml(110, 30, 80, 10)
        row = (GPURow(7, 52, 70, True, False),)
        transient = (GPURow(7, 52, 68, True, False),)
        with patch.object(driver, "_read_rows", side_effect=[transient, row, row, row]):
            self.assertEqual(driver.snapshot(uuid), GPUUsage(110, 30, 70, row))
        with (patch.object(driver, "_read_rows", side_effect=[transient, row] * 3),
              self.assertRaises(NVMLObservationError) as unknown):
            driver.snapshot(uuid)
        self.assertEqual(unknown.exception.reason, "process_observation")

    def test_b4b_r01_display_reader_requires_process_permission(self):
        path = MagicMock()
        process = path.return_value
        executable = process.__truediv__.return_value.resolve.return_value
        executable.name = "Xorg"
        executable.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o755)
        executable.is_relative_to.return_value = True
        row = GPURow(7, 52, 70, False, True)
        with (patch.object(memory_observation, "Path", path),
              patch.object(memory_observation, "_socket_inodes", side_effect=PermissionError) as sockets):
            self.assertFalse(memory_observation.display_process(row))
            sockets.assert_called_once()
            sockets.reset_mock()
            self.assertFalse(memory_observation.display_process(dataclasses.replace(row, compute=True)))
            sockets.assert_not_called()

    def test_r05_nvml_dual_rows_deduplicate_and_distinguish(self):
        driver = memory.NVIDIA.__new__(memory.NVIDIA)
        with patch.object(driver, "_rows", side_effect=[{7: 9, 12: 3}, {7: 9}]), patch(
            "basalt_bridge.integration.memory_observation._process_stat", return_value=(b"R", 1, 52),
        ):
            self.assertEqual(driver._read_rows(None), (GPURow(7, 52, 9, True, True), GPURow(12, 52, 3, True, False)))
        with (patch.object(driver, "_rows", side_effect=[{7: 9}, {7: 10}]),
              self.assertRaises(NVMLObservationError) as unknown):
            driver._read_rows(None)
        self.assertEqual(unknown.exception.reason, "process_observation")
