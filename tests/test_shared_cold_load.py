"""Exercise shared admission with the real Runtime, supervised mock server and CPU telemetry."""

import dataclasses
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from basalt_bridge.generation import chat_payload
from basalt_bridge.integration import memory
from basalt_bridge.integration.cold_admission import SharedColdLoad, VRAM_FLOOR, available_for
from basalt_bridge.integration.http import HTTPPolicy, PostRoute
from basalt_bridge.integration.memory_observation import GPURow, GPUUsage, RAM
from basalt_bridge.integration.observation_gate import observation_scope, observation_window, observe_read
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode

from .support import FAST, Installation


GIB = 1 << 30
MIB = 1 << 20
UUID = "gpu-00000000-0000-0000-0000-000000000000"
CARD = memory.GPU(0, UUID, "pci-test", 16 * 1024, 14 * 1024)


class SharedColdLoadTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.install = Installation(Path(area.name))
        self.install.behavior("b2_shared_ready")
        self.ram = RAM(36 * GIB, (), (), False)
        self.free = 14 * GIB
        self.loaded_free = 2 * GIB
        self.external = GPURow(99001, 2, 700 * MIB, False, True)
        self.model = self.install.model
        self.cuda = Mock()
        self.cuda.get_allocator_backend.return_value = "native"
        self.cuda.memory_stats.return_value = {"active_bytes.all.current": 0, "reserved_bytes.all.current": 0}
        self.management = Mock()
        self.management.current_loaded_models = []
        timing = dataclasses.replace(FAST, load=3, generate=3, park=1, settle=0.6)
        self.runtime = Runtime(self.install.config(), timing=timing, memory=self.factory)
        self.replace(memory, "_gpus", return_value=(CARD,))
        self.replace(memory, "read_ram", side_effect=lambda _: self.ram)
        self.replace(memory.ManagedMemory, "_verify_version", return_value=b"v0.7.3")
        self.replace(memory.ManagedMemory, "_native_query", return_value=b"--ram-reserve-mib")
        self.replace(memory.ManagedMemory, "_shared_platform", return_value=True)
        self.replace(memory, "_torch_uuid", return_value=UUID)
        self.replace(memory, "_gpu_key", return_value=("boot", "driver", UUID, CARD.bus, CARD.total, 3))
        self.addCleanup(self.runtime.stop)

    def replace(self, owner, name, **kwargs):
        patcher = patch.object(owner, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def factory(self, gpu, environment, *, plan, floor_mib, history, deadline):
        result = memory.ManagedMemory.__new__(memory.ManagedMemory)
        result.uuid = UUID
        result._sensor = SimpleNamespace(snapshot=self.gpu_sample, compute_ordinals=lambda: ((0, UUID),))
        result._ordinals = ((0, UUID),)
        result._topology = memory._topology((CARD,))
        result._card_at_start = CARD
        result._devices = {0: UUID}
        result._device = SimpleNamespace(index=0, type="cuda")
        result._epoch = memory._gpu_key(CARD, self.cuda)
        result._management = self.management
        result._cuda = self.cuda
        result._plan = plan
        result._history = history
        result._floor = floor_mib * MIB
        result._native_reserve = 2 * GIB
        result._native_verified = False
        result._min_free_vram = getattr(self, "known", 0)
        result._saved_vram = None
        result._sleep_sample = None
        result._sleep_pids = set()
        result._leader = None
        result._seen = {}
        return result

    def routes(self):
        path = self.install.root / "operations"
        return [json.loads(line)[0] for line in path.read_text().splitlines()] if path.exists() else []

    def gpu_sample(self, uuid):
        assert uuid == UUID
        rows = [GPURow(os.getpid(), 3, 222 * MIB, True, False), self.external]
        free = self.free
        used = 15 * GIB - free
        if getattr(self, "fully_attributed", False):
            rows = []
            used = 0
        phase = self.install.root / "gpu_phase"
        child = self.runtime._child
        if child is not None and child.pid and child.alive() and phase.exists() and (
                phase.read_text() == f"{child.pid} loaded"):
            owned_bytes = 12 * GIB
            rows.append(GPURow(child.pid, memory._pid_start(child.pid), owned_bytes, True, False))
            used += owned_bytes
            free = self.loaded_free
        return GPUUsage(16 * GIB, free, used, tuple(rows))

    def generate(self, interrupt=lambda: None, publish=None):
        payload = chat_payload(self.model, "", "prompt", 8, {"sampling_mode": "model_default"}, 0)
        return self.runtime.generate(self.model, payload, refresh=lambda: self.model, interrupt=interrupt,
                                     publish=publish)

    def test_shared_first_and_follow_up_wake_without_mediation(self):
        self.assertTrue(self.generate()[0])
        self.assertEqual(self.routes(), ["/v1/load", PostRoute.CHAT.value, "/sleep"])
        self.assertEqual(len(self.runtime._memory_history), 3)
        self.fully_attributed = True
        self.assertTrue(self.generate()[0])
        self.assertEqual(self.routes(), ["/v1/load", PostRoute.CHAT.value, "/sleep",
                                         "/wake", PostRoute.CHAT.value, "/sleep"])
        self.management.free_memory.assert_not_called()
        self.management.soft_empty_cache.assert_not_called()

    def test_preflight_rejections_have_no_child_or_post(self):
        normal = self.gpu_sample(UUID)
        failures = [
            (dataclasses.replace(normal, free=5 * GIB, used=10 * GIB), self.ram, 0, "measured VRAM headroom"),
            (normal, self.ram, normal.free + 1, "known Managed requirement"),
            (dataclasses.replace(normal, used=1), self.ram, 0, "memory accounting"),
            (dataclasses.replace(normal, rows=(dataclasses.replace(self.external, compute=True),)), self.ram, 0,
             "unknown process allocation"),
            (normal, dataclasses.replace(self.ram, pressured=True), 0, "RAM pressure"),
        ]
        for gpu, ram, known, message in failures:
            with self.subTest(message=message), patch.object(self, "gpu_sample", return_value=gpu):
                self.ram, self.known = ram, known
                with self.assertRaisesRegex(BasaltError, message):
                    self.generate()
                self.assertIsNone(self.runtime._child)
                self.assertEqual(self.install.starts(), [])
                self.assertEqual(self.routes(), [])
        self.management.free_memory.assert_not_called()

    def test_shared_trial_never_evicts_a_live_tensor(self):
        self.cuda.memory_stats.return_value = {"active_bytes.all.current": MIB,
                                               "reserved_bytes.all.current": MIB}
        self.cuda.memory_snapshot.return_value = [{"device": 0, "blocks": [
            {"state": "active_allocated", "address": 10, "requested_size": MIB, "size": MIB}
        ]}]
        with self.assertRaisesRegex(BasaltError, "live GPU allocation"):
            self.generate()
        self.management.free_memory.assert_not_called()
        self.management.soft_empty_cache.assert_not_called()
        self.assertEqual(self.install.starts(), [])
        self.assertEqual(self.routes(), [])

    def test_registration_refusal_cleans_owned_child(self):
        sample = self.gpu_sample

        def after_spawn(uuid):
            row = sample(uuid)
            if self.install.starts():
                return dataclasses.replace(row, free=5 * GIB, used=10 * GIB)
            return row

        # Registration is allowed to complete, then the cold comparison must fail.
        with patch.object(self, "gpu_sample", side_effect=after_spawn):
            with self.assertRaisesRegex(BasaltError, "measured VRAM headroom"):
                self.generate()
        self.assertEqual(len(self.install.starts()), 1)
        self.assertEqual(self.routes(), [])
        self.assertIsNone(self.runtime._child)

    def test_cancel_during_registration_recovers_the_bound_owner(self):
        self.install.behavior("b2_shared_registration")
        cancelled = threading.Event()

        def interrupt():
            if cancelled.is_set():
                raise InterruptedError("registration interrupted")

        with patch.object(self.runtime, "_stop_gpu_owner", wraps=self.runtime._stop_gpu_owner) as stop:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.generate, interrupt)
                deadline = time.monotonic() + 2
                while not self.install.starts() and time.monotonic() < deadline and not pending.done():
                    time.sleep(0.015)
                self.assertEqual(len(self.install.starts()), 1)
                cancelled.set()
                with self.assertRaises(InterruptedError):
                    pending.result(timeout=4)
            self.assertEqual(stop.call_count, 1)
        self.assertIsNone(self.runtime._child)
        self.assertIsNone(self.runtime._gpu_owner)
        self.assertFalse(self.runtime._gpu_fault)
        self.assertEqual(self.routes(), [])
        self.install.behavior("b2_shared_ready")
        self.assertTrue(self.generate()[0])

    def test_vram_falls_during_an_inflight_load(self):
        sample = self.gpu_sample

        def underpressure(uuid):
            gpu = sample(uuid)
            if "/v1/load" in self.routes():
                return dataclasses.replace(gpu, free=VRAM_FLOOR - 1)
            return gpu

        self.install.behavior("b2_shared_slow_load")
        with patch.object(self, "gpu_sample", side_effect=underpressure):
            with self.assertRaisesRegex(BasaltError, "operating floor"):
                self.generate()
        self.assertEqual(self.routes(), ["/v1/load"])
        self.assertFalse(self.runtime._memory_history)
        self.assertIsNone(self.runtime._child)

    def test_load_and_chat_send_gates_use_fresh_observations(self):
        confirm_load = memory.ManagedMemory.confirm_shared_load
        confirm_chat = memory.ManagedMemory.confirm_shared_chat
        original = self.free

        def invalidate_load(instance, *args):
            self.free = 6 * GIB
            try:
                confirm_load(instance, *args)
            finally:
                self.free = original

        with patch.object(memory.ManagedMemory, "confirm_shared_load", invalidate_load):
            with self.assertRaisesRegex(BasaltError, "measured VRAM headroom"):
                self.generate()
        self.assertEqual(self.routes(), [])
        self.assertIsNone(self.runtime._child)

        def invalidate_chat(instance, *args):
            self.loaded_free = VRAM_FLOOR - 1
            confirm_chat(instance, *args)

        with patch.object(memory.ManagedMemory, "confirm_shared_chat", invalidate_chat):
            with self.assertRaisesRegex(BasaltError, "measured VRAM headroom"):
                self.generate()
        self.assertEqual(self.routes(), ["/v1/load"])
        self.assertFalse(self.runtime._memory_history)
        self.assertIsNone(self.runtime._child)
        self.loaded_free = 2 * GIB
        self.assertTrue(self.generate()[0])
        self.assertEqual(self.routes(), ["/v1/load", "/v1/load", PostRoute.CHAT.value, "/sleep"])

    def test_internal_retries_fail_once_at_bridge_and_explicit_retry_works(self):
        self.install.behavior("b2_shared_allocation_error")
        with self.assertRaises(BasaltError) as failed:
            self.generate()
        self.assertIs(failed.exception.code, ErrorCode.CAPACITY)
        attempts = (self.install.root / "engine_attempts").read_text().splitlines()
        self.assertEqual(len(attempts), 2)
        for pid in attempts:
            process = Path("/proc") / pid
            if process.exists():
                self.assertIn(memory._process_stat(process)[0], (b"Z", b"X"))
        self.assertEqual(self.routes(), ["/v1/load"])
        self.assertIsNone(self.runtime._child)
        self.assertFalse(self.runtime._memory_history)
        self.install.behavior("b2_shared_ready")
        self.assertTrue(self.generate()[0])

    def test_chat_failure_and_publication_failure_discard_provisional_measurements(self):
        self.install.behavior("b2_shared_chat_error")
        prior = ("existing", False)
        self.runtime._memory_history[prior] = (1, 1)
        with self.assertRaises(BasaltError):
            self.generate()
        self.assertEqual(self.runtime._memory_history, {prior: (1, 1)})
        self.install.behavior("b2_shared_ready")

        def invalid_output(_):
            raise ValueError("output cannot be formed")

        with self.assertRaisesRegex(ValueError, "cannot be formed"):
            self.generate(publish=invalid_output)
        self.assertEqual(self.runtime._memory_history, {prior: (1, 1)})

    def test_post_load_cancel_and_failed_auto_return_do_not_commit(self):
        original = memory.ManagedMemory.finish_shared_chat
        cancel = threading.Event()

        def finish(memory, *args):
            original(memory, *args)
            cancel.set()

        def interrupt():
            if cancel.is_set():
                raise InterruptedError("fixture interrupted")

        with patch.object(memory.ManagedMemory, "finish_shared_chat", finish):
            with self.assertRaises(InterruptedError):
                self.generate(interrupt)
        self.assertFalse(self.runtime._memory_history)
        self.assertIsNone(self.runtime._child)
        cancel.clear()

        with patch.object(memory.ManagedMemory, "released", return_value=False):
            with self.assertRaises(BasaltError) as failed:
                self.generate()
        self.assertIs(failed.exception.code, ErrorCode.STOP)
        self.assertFalse(self.runtime._memory_history)
        self.assertTrue(self.runtime._gpu_fault)
        self.runtime.stop()

    def test_final_epoch_change_and_final_listener_failure_do_not_commit(self):
        for failure in ("epoch", "generation", "listener"):
            with self.subTest(failure=failure):
                self.runtime.stop()
                patcher = None

                def publish(answer):
                    nonlocal patcher
                    if failure == "epoch":
                        self.runtime._stop_epoch += 1
                    elif failure == "generation":
                        self.runtime._generation += 1
                    else:
                        patcher = patch.object(self.runtime._child, "verify_listener", return_value=False)
                        patcher.start()
                    return answer

                try:
                    with self.assertRaises(BasaltError):
                        self.generate(publish=publish)
                finally:
                    if patcher:
                        patcher.stop()
                self.assertFalse(self.runtime._memory_history)

    def test_cancel_deadline_and_pressure_stop_an_inflight_load(self):
        for reason, code in (("cancel", None), ("deadline", ErrorCode.DEADLINE), ("pressure", ErrorCode.RAM)):
            with self.subTest(reason=reason):
                self.runtime.stop()
                operations = self.install.root / "operations"
                operations.unlink(missing_ok=True)
                self.install.behavior("b2_shared_slow_load")
                if reason == "deadline":
                    self.runtime._timing = dataclasses.replace(FAST, startup=0.95, load=0.95, generate=2,
                                                                settle=0.6, http=HTTPPolicy(0.3, 0.4, 0.7))
                else:
                    self.runtime._timing = dataclasses.replace(FAST, load=3, generate=3, park=1, settle=0.6)
                self.ram = dataclasses.replace(self.ram, pressured=False)
                cancelled = threading.Event()
                start = time.monotonic()

                def interrupt():
                    if cancelled.is_set():
                        raise InterruptedError("fixture interrupted")

                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(self.generate, interrupt)
                    while "/v1/load" not in self.routes() and time.monotonic() - start < 3 and not result.done():
                        time.sleep(0.01)
                    self.assertEqual(self.routes(), ["/v1/load"])
                    if reason == "cancel":
                        cancelled.set()
                    elif reason == "pressure":
                        self.ram = dataclasses.replace(self.ram, pressured=True)
                    with self.assertRaises(InterruptedError if code is None else BasaltError) as error:
                        result.result(timeout=5)
                    if code is not None:
                        self.assertIs(error.exception.code, code)
                self.assertIsNone(self.runtime._child)
                self.assertFalse(self.runtime._memory_history)

    def test_observation_stall_stops_child_and_requires_verified_recovery(self):
        sample = self.gpu_sample
        unblock = threading.Event()
        observed = threading.Event()
        returned = threading.Event()

        def blocked(uuid):
            if "/v1/load" in self.routes() and not unblock.is_set():
                observed.set()
                unblock.wait()
                returned.set()
            return sample(uuid)

        self.install.behavior("b2_shared_slow_load")
        try:
            with patch.object(self, "gpu_sample", side_effect=blocked):
                with self.assertRaisesRegex(BasaltError, "release is unverified"):
                    self.generate()
                self.assertTrue(observed.is_set())
                self.assertFalse(returned.is_set())
                self.assertIsNone(self.runtime._child)
                self.assertTrue(self.runtime._gpu_fault)
                self.assertFalse(self.runtime._memory_history)
                with self.assertRaisesRegex(BasaltError, "release is unverified"):
                    self.generate()
        finally:
            unblock.set()
        self.assertTrue(returned.wait(2))
        deadline = time.monotonic() + 2
        while True:
            try:
                self.runtime.stop()
                break
            except BasaltError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        self.install.behavior("b2_shared_ready")
        self.assertTrue(self.generate()[0])


class SharedAccountingTests(unittest.TestCase):
    def test_known_budget_with_room_and_independent_extra(self):
        self.assertTrue(available_for(600, 128, 600))
        self.assertFalse(available_for(600, 128, 0, 600))
        self.assertTrue(available_for(728, 128, 600, 600))

    def test_owned_growth_is_not_counted_as_external_variation(self):
        trial = SharedColdLoad(RAM(36 * GIB, (), (), False), 0)
        gfx = GPURow(31, 1, 600 * MIB, False, True)
        engine = GPURow(32, 2, 11 * GIB, True, False)
        trial.sample(GPUUsage(16 * GIB, 14 * GIB, GIB, (gfx,)), (2, 3), {})
        trial.sample(GPUUsage(16 * GIB, 3 * GIB, 12 * GIB, (gfx, engine)),
                     (2, 3), {32: 2}, allow_owned=True)
        self.assertEqual(trial.floor, VRAM_FLOOR)

    def test_late_observation_has_no_consumer_and_cannot_overlap(self):
        blocked = threading.Event()
        completed = threading.Event()

        def slow():
            blocked.wait()
            completed.set()
            return "stale"

        try:
            with observation_scope(time.monotonic() + 1, timeout=0.04):
                with self.assertRaisesRegex(BasaltError, "did not finish"):
                    observe_read(slow)
            with self.assertRaisesRegex(BasaltError, "still pending"):
                observe_read(lambda: "unexpected")
        finally:
            blocked.set()
        self.assertTrue(completed.wait(1))
        deadline = time.monotonic() + 1
        while True:
            try:
                self.assertEqual(observe_read(lambda: "fresh"), "fresh")
                break
            except BasaltError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)

    def test_operation_deadline_is_distinct_from_observation_timeout(self):
        called = Mock()
        with observation_scope(time.monotonic() + 1, timeout=0):
            with observation_window(), self.assertRaises(BasaltError) as error:
                observe_read(called)
        self.assertIs(error.exception.code, ErrorCode.OBSERVATION)
        with observation_scope(time.monotonic() - 1, timeout=2):
            with observation_window(), self.assertRaises(BasaltError) as error:
                observe_read(called)
        self.assertIs(error.exception.code, ErrorCode.DEADLINE)
        called.assert_not_called()
