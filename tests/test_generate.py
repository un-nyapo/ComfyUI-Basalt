import dataclasses
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import chat_payload, chat_result
from basalt_bridge.integration.http import BasaltClient, PostRoute
from basalt_bridge.integration.memory import GPU, _physical_gpu
from basalt_bridge.integration.planning import ProbeRecoveryError
from basalt_bridge.runtime import Runtime, cache_available
from basalt_bridge.types import BasaltError, ErrorCode, MemoryControl, MemoryPolicy, Mode, ModelPhase, ModelSpec

from .fake_basalt import sample_response
from .support import FAST, Installation, http_server
from .test_runtime import wait_until


class GenerateInputs(unittest.TestCase):
    def setUp(self):
        self.model = ModelSpec("sample", None, mode=Mode.EXTERNAL)

    def payload(self, mode="model_default", seed=0, max_tokens=0, **options):
        return chat_payload(self.model, "", "  prompt  ", max_tokens, {"sampling_mode": mode, **options}, seed)

    def test_b01_modes_and_zero(self):
        default = self.payload(temperature=30)
        self.assertEqual(default, {"model": "sample", "messages": [{"role": "user", "content": "  prompt  "}],
                                   "stream": False, "seed": 0})
        greedy = self.payload("greedy", seed=2**32 - 1, max_tokens=2048, top_k=6)
        self.assertEqual({key: greedy[key] for key in ("seed", "max_tokens", "temperature", "thinking_temperature")},
                         {"seed": 2**32 - 1, "max_tokens": 2048, "temperature": 0, "thinking_temperature": 0})
        self.assertNotIn("top_k", greedy)
        custom = self.payload("custom", top_k=-1, min_p=0.3, thinking_temperature=0.1)
        self.assertEqual((custom["repetition_penalty"], custom["top_k"], custom["min_p"]), (1.0, -1, 0.3))
        self.assertNotIn("thinking_temperature", custom)

    def test_b02_bad_values(self):
        for options in ({"seed": True}, {"seed": -1}, {"seed": 2**32}, {"max_tokens": 2**31},
                        {"max_tokens": 0.5}, {"mode": "unknown"}, {"mode": "custom", "top_k": True},
                        {"mode": "custom", "top_k": -2}, {"mode": "custom", "temperature": float("inf")},
                        {"mode": "custom", "presence_penalty": 1e90}, {"mode": "custom", "top_p": 1e-90},
                        {"mode": "custom", "top_p": 0}, {"mode": "custom", "min_p": 1.1},
                        {"mode": "custom", "repetition_penalty": 0}):
            with self.subTest(options=options), self.assertRaises(BasaltError):
                self.payload(**options)

    def test_b03_result_content_and_truncation(self):
        message = {"role": "assistant", "content": " <think> literal </think> ", "reasoning_content": " some "}
        choice = {"index": 0, "message": message, "finish_reason": "length"}
        body = {"object": "chat.completion", "id": "unique", "model": "sample", "choices": [choice]}
        self.assertEqual(chat_result(200, body, "sample"), (message["content"], message["reasoning_content"], True))
        for change in ({"model": "other"}, {"id": ""}, {"choices": [choice, choice]}, {"error": {}},
                       {"choices": [dict(choice, index=False)]},
                       {"choices": [dict(choice, finish_reason="tool_calls")]},
                       {"choices": [dict(choice, message=dict(message, content=None))]}):
            with self.subTest(change=change), self.assertRaises(BasaltError):
                chat_result(200, body | change, "sample")

    def test_b04_external_cannot_control_process_or_server(self):
        body = {"object": "chat.completion", "id": "unique", "model": "sample",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "text"}, "finish_reason": "stop"}]}

        def reply(path, key):
            if key != "Bearer configured-secret":
                return 401, {}, {}
            return (200, body, {}) if path == PostRoute.CHAT.value else (*sample_response(path), {})

        with http_server(reply) as (port, requests):
            url = f"http://127.0.0.1:{port}"
            runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url=url, external_key="configured-secret"),
                              timing=FAST, processes=object(), memory=None)
            self.assertEqual(runtime.generate(self.model, self.payload(), refresh=None, interrupt=lambda: None),
                             ("text", "", False))
            with self.assertRaises(BasaltError):
                runtime.generate(dataclasses.replace(self.model, model_id="not registered"), self.payload(),
                                 refresh=None, interrupt=lambda: None)
            with self.assertRaises(BasaltError):
                BasaltClient(url, "configured-secret").post(PostRoute.SLEEP, {}, time.monotonic() + 1)
            self.assertEqual([path for method, path, _ in requests if method == "POST"], [PostRoute.CHAT.value])

    def test_b4b_external_explicit_policies_and_operations(self):
        def reply(path, key):
            if path == PostRoute.CHAT.value:
                return 200, {"object": "chat.completion", "id": "explicit-auto", "model": "sample",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "text"},
                                          "finish_reason": "stop"}]}, {}
            return (*sample_response(path, "sample"), {})

        with (http_server(reply) as (port, requests),
              patch("basalt_bridge.integration.memory.run_probe") as probe):
            runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}"),
                              timing=FAST, processes=object(), memory=None)
            payload = self.payload()
            for policy in (MemoryPolicy.KEEP, MemoryPolicy.SLEEP, MemoryPolicy.UNLOAD):
                with self.assertRaisesRegex(BasaltError, "External"):
                    runtime.generate(self.model, payload, refresh=None, interrupt=lambda: None, memory_policy=policy)
            for action in MemoryControl:
                with self.assertRaisesRegex(BasaltError, "External"):
                    runtime.memory_control(action)
            self.assertEqual(requests, [])
            self.assertEqual(runtime.generate(self.model, payload, refresh=None, interrupt=lambda: None,
                                              memory_policy=MemoryPolicy.AUTO), ("text", "", False))
            self.assertEqual([route for method, route, _ in requests if method == "POST"], [PostRoute.CHAT.value])
            probe.assert_not_called()

    def test_b4b_r03_cuda_driver_proves_effective_native_order(self):
        first = GPU(0, "gpu-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "0000:4a:00.0", 16000, 10000)
        second = GPU(1, "gpu-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "0000:32:00.0", 16000, 10000)
        cards = (second, first)
        ordinals = ((0, first.uuid), (1, second.uuid))
        for order in ("FASTEST_FIRST", "PCI_BUS_ID", None):
            environment = {"CUDA_DEVICE_ORDER": order} if order is not None else {}
            with self.subTest(order=order), patch("basalt_bridge.integration.memory.cuda_bound_uuid") as cuda:
                # NVML index 0 points at A, but the actual CUDA PCI ordinal 0 points at B.
                cuda.return_value = second.uuid
                with self.assertRaisesRegex(BasaltError, "actual CUDA device UUID"):
                    _physical_gpu(cards, ordinals, 0, environment, 50)
                cuda.assert_called_once_with({"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": "0"}, 50)

                # The actual probe agrees after selection through a visibility list.
                cuda.return_value = first.uuid
                self.assertEqual(_physical_gpu(cards, ordinals, 1,
                                               environment | {"CUDA_VISIBLE_DEVICES": "1,0"}, 50), first)
                self.assertEqual(_physical_gpu(cards, ordinals, 0,
                                               environment | {"CUDA_VISIBLE_DEVICES": "GPU-aaaa,GPU-bbbb"}, 50), first)
                for invalid, index in (("-1,0", 1), ("GPU-aaaa,,GPU-bbbb", 2), ("GPU-unknown", 0)):
                    with self.assertRaises(BasaltError):
                        _physical_gpu(cards, ordinals, index, environment | {"CUDA_VISIBLE_DEVICES": invalid}, 50)
        with patch("basalt_bridge.integration.memory.cuda_bound_uuid", return_value=second.uuid):
            # Reordering the NVML inventory also changes its default native selection.
            self.assertEqual(_physical_gpu(cards, ((0, second.uuid), (1, first.uuid)), 0, {}, 50), second)


class GPUStub:
    def __init__(self, events, *, sleep=True, released=True):
        self.events = events
        self.sleep = sleep
        self.is_released = released
        self.ram_ok = True

    def prepare(self, *, waking, leader, deadline, check, admission=None):
        if leader is not None:
            self.events.append(("prepare", waking))

    def track_owner(self, pid):
        pass

    def used(self, pid):
        return 0

    def confirm_admission(self, pid):
        pass

    def observe_load(self, pid):
        pass

    def finish_load(self, pid, *, waking):
        pass

    def remember_load(self):
        pass

    def remember_sleep(self, pid):
        pass

    def require_ram(self, leader=None):
        self.events.append(("ram", leader))
        if not self.ram_ok:
            raise BasaltError(ErrorCode.RAM, "Fixture RAM safety floor is not met.")

    def can_sleep(self, pid):
        return self.sleep

    def released(self, pid, deadline):
        self.events.append(("release", pid))
        return self.is_released


class ManagedGenerateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.install = Installation(Path(directory.name))
        self.install.behavior("b2_ready")
        self.events = []
        self.memory = GPUStub(self.events)
        self.runtime = Runtime(self.install.config(), timing=dataclasses.replace(FAST, load=2, generate=3, park=1, settle=0.5),
                               memory=lambda *args, **kwargs: self.memory)
        self.addCleanup(self.runtime.stop)

    def routes(self):
        path = self.install.root / "operations"
        return [json.loads(line)[0] for line in path.read_text().splitlines()] if path.exists() else []

    def generate(self, model=None, interrupt=lambda: None, policy=MemoryPolicy.AUTO, publish=None):
        model = model or self.install.model
        payload = chat_payload(model, "", "prompt", 128, {"sampling_mode": "model_default"}, 0)
        return self.runtime.generate(model, payload, refresh=lambda: model, interrupt=interrupt,
                                     memory_policy=policy, publish=publish)

    def test_b06_sleep_before_output_same_config_wake(self):
        self.assertEqual(self.generate(), ("  <tag>本文 ", " thought ", False))
        initial = self.runtime.status()
        self.assertTrue(initial.external_sleep)
        self.assertEqual(self.events[0], ("prepare", False))
        self.assertEqual([event[0] for event in self.events[-2:]], ["release", "ram"])
        alternative_profile = dataclasses.replace(self.install.model, profile_digest="different")
        self.assertEqual(self.generate(alternative_profile)[0], "  <tag>本文 ")
        self.assertEqual(self.install.starts(), [str(initial.pid)])
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep",
                                         "/wake", "/v1/chat/completions", "/sleep"])
        self.assertIn(("prepare", True), self.events)

    def test_b07_sleep_refusal_unload_and_hold_recovery(self):
        self.install.behavior("b2_no_ram")
        self.generate()
        state = self.runtime.status()
        self.assertTrue(state.external_sleep)
        self.assertEqual(state.models[0].phase.value, "Unloaded")
        self.generate()
        self.assertEqual(len(self.install.starts()), 2)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep", "/v1/unload"] * 2)

    def test_b08_lost_sleep_response_reconciles_without_resend(self):
        self.install.behavior("b2_sleep_lost")
        self.generate()
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])
        self.assertTrue(self.runtime.status().external_sleep)

    def test_b09_switch_reaps_old_child(self):
        self.generate()
        first = self.runtime.status().pid
        self.generate(dataclasses.replace(self.install.model, max_context=4096))
        self.assertEqual(len(self.install.starts()), 2)
        self.assertNotEqual(self.runtime.status().pid, first)
        self.assertFalse(Path(f"/proc/{first}").exists())

    def test_b10_response_mismatch_returns_gpu_and_no_output(self):
        self.install.behavior("b2_wrong_model")
        with self.assertRaises(BasaltError) as context:
            self.generate()
        self.assertIs(context.exception.code, ErrorCode.RESPONSE)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])

    def test_b11_unverified_release_suppresses_output_and_latches(self):
        self.memory.is_released = False
        try:
            with self.assertRaises(BasaltError) as context:
                self.generate()
            self.assertIs(context.exception.code, ErrorCode.STOP)
            with self.assertRaises(BasaltError):
                self.generate()
            self.assertEqual(len(self.install.starts()), 1)
        finally:
            self.memory.is_released = True
        self.runtime.stop()
        self.generate()
        self.assertEqual(len(self.install.starts()), 2)

    def test_b12_public_stop_cancels_in_flight_without_resend(self):
        self.install.behavior("b2_pending")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.generate)
            wait_until(lambda: "/v1/chat/completions" in self.routes())
            self.runtime.stop()
            with self.assertRaises(BasaltError) as context:
                pending.result(timeout=5)
        self.assertIs(context.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(self.routes().count("/v1/chat/completions"), 1)
        self.assertIsNone(self.runtime.status().pid)

    def test_keep_publication_yields_owned_cleanup_to_concurrent_stop(self):
        publishing = threading.Event()
        continue_publication = threading.Event()

        def publish(answer):
            publishing.set()
            if not continue_publication.wait(5):
                raise AssertionError("publication was not released")
            return answer

        with (patch.object(self.runtime._processes, "stop", wraps=self.runtime._processes.stop) as process_stop,
              ThreadPoolExecutor(max_workers=2) as pool):
            pending = pool.submit(self.generate, policy=MemoryPolicy.KEEP, publish=publish)
            self.assertTrue(publishing.wait(5))
            try:
                stopping = pool.submit(self.runtime.stop)
                wait_until(lambda: self.runtime._stopping is not None)
                self.assertFalse(stopping.done())
                self.assertEqual(process_stop.call_count, 0)
            finally:
                continue_publication.set()
            with self.assertRaises(BasaltError) as context:
                pending.result(timeout=5)
            self.assertIs(context.exception.code, ErrorCode.CANCELLED)
            self.assertIsNone(stopping.result(timeout=5).pid)
            self.assertEqual(process_stop.call_count, 1)
            self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions"])

        self.assertTrue(self.generate(policy=MemoryPolicy.KEEP)[0])
        self.assertEqual(len(self.install.starts()), 2)
        self.assertFalse(self.runtime.status().external_sleep)

    def test_b13_interrupt_preserves_exception_and_recovers(self):
        class Interrupted(Exception):
            pass

        signal = threading.Event()
        self.install.behavior("b2_pending")

        def interrupt():
            if signal.is_set():
                raise Interrupted

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.generate, interrupt=interrupt)
            wait_until(lambda: "/v1/chat/completions" in self.routes())
            signal.set()
            with self.assertRaises(Interrupted):
                pending.result(timeout=5)
        self.assertEqual(self.routes().count("/v1/chat/completions"), 1)
        self.assertIsNone(self.runtime.status().pid)
        self.install.behavior("b2_ready")
        self.assertTrue(self.generate()[0])


    def test_r02_failed_gpu_preparation_never_dispatches_wake(self):
        self.generate()
        previous = self.routes()
        self.assertEqual(previous[-1], "/sleep")

        def shortfall(*, waking, **kwargs):
            self.assertTrue(waking)
            raise BasaltError(ErrorCode.UNSUPPORTED, "RAM after preparation is insufficient.")

        self.memory.prepare = shortfall
        with self.assertRaisesRegex(BasaltError, "RAM after preparation"):
            self.generate()
        self.assertEqual(self.routes(), previous)


    def test_b4b_b02_post_sleep_ram_routes_to_unload_then_shutdown(self):
        self.memory.ram_ok = False
        with patch("basalt_bridge.runtime._runtime", self.runtime):
            with self.assertRaises(BasaltError) as failure:
                self.generate()
            self.assertIs(failure.exception.code, ErrorCode.RAM)
            self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep", "/v1/unload"])
            self.assertIsNone(self.runtime.status().pid)
            ram_samples = [leader for kind, leader in self.events if kind == "ram"]
            self.assertEqual(len(ram_samples), 3)
            self.assertEqual(ram_samples[:2], [int(self.install.starts()[0])] * 2)
            self.assertIsNone(ram_samples[-1])
            self.assertTrue(cache_available(self.runtime.config))
            self.memory.ram_ok = True
            self.assertTrue(self.generate()[0])

    def test_b4b_b02_explicit_unload_and_shutdown_do_not_check_floor(self):
        self.generate(policy=MemoryPolicy.KEEP)
        self.memory.ram_ok = False
        self.assertTrue(self.runtime.memory_control(MemoryControl.UNLOAD).changed)
        self.assertFalse(self.runtime.memory_control(MemoryControl.UNLOAD).changed)
        self.assertTrue(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
        self.assertFalse(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
        self.assertNotIn("ram", [kind for kind, _ in self.events])

    def test_b4b_b02_explicit_sleep_failure_distinct_from_recovery(self):
        self.install.behavior("b2_no_ram")
        self.generate(policy=MemoryPolicy.KEEP)
        with self.assertRaisesRegex(BasaltError, "Separate GPU recovery succeeded"):
            self.runtime.memory_control(MemoryControl.SLEEP)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep", "/v1/unload"])
        self.assertIs(self.runtime.status().models[0].phase, ModelPhase.UNLOADED)

    def test_b4b_b03_shutdown_race_and_cache(self):
        with patch("basalt_bridge.runtime._runtime", self.runtime):
            self.assertFalse(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
            self.assertFalse(self.runtime.memory_control(MemoryControl.SLEEP).changed)
            self.assertFalse(self.runtime.memory_control(MemoryControl.UNLOAD).changed)
            self.assertEqual(self.install.starts(), [])
            self.generate(policy=MemoryPolicy.KEEP)
            self.assertTrue(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
            self.assertTrue(cache_available(self.runtime.config))

            self.generate(policy=MemoryPolicy.KEEP)
            invoked = threading.Event()
            proceed = threading.Event()
            release = self.runtime._processes.stop
            calls = []

            def blocked(child, *args):
                calls.append(child)
                invoked.set()
                if not proceed.wait(5):
                    raise AssertionError("shutdown gate was not released")
                return release(child, *args)

            with patch.object(self.runtime._processes, "stop", side_effect=blocked):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    explicit = pool.submit(self.runtime.memory_control, MemoryControl.SHUTDOWN)
                    try:
                        self.assertTrue(invoked.wait(3))
                        external = pool.submit(self.runtime.stop)
                        wait_until(lambda: self.runtime._stopping is not None)
                    finally:
                        proceed.set()
                    with self.assertRaises(BasaltError) as failure:
                        explicit.result(timeout=6)
                    self.assertIs(failure.exception.code, ErrorCode.CANCELLED)
                    self.assertIsNone(external.result(timeout=6).pid)
            self.assertEqual(len(calls), 1)
            self.assertTrue(cache_available(self.runtime.config))

    def test_b4b_b03_shutdown_cancel_and_unverified_recovery(self):
        self.generate(policy=MemoryPolicy.KEEP)
        pid = self.runtime.status().pid

        def cancel():
            raise BasaltError(ErrorCode.CANCELLED, "fixture interrupt")

        with self.assertRaisesRegex(BasaltError, "fixture interrupt"):
            self.runtime.memory_control(MemoryControl.SHUTDOWN, interrupt=cancel)
        self.assertEqual(self.runtime.status().pid, pid)
        self.memory.is_released = False
        try:
            with patch("basalt_bridge.runtime._runtime", self.runtime):
                with self.assertRaises(BasaltError) as failure:
                    self.runtime.memory_control(MemoryControl.SHUTDOWN)
                self.assertIs(failure.exception.code, ErrorCode.STOP)
                self.assertFalse(cache_available(self.runtime.config))
        finally:
            self.memory.is_released = True
        self.assertTrue(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)

    def test_b4b_b04_four_policies_share_effective_plan(self):
        self.generate(policy=MemoryPolicy.KEEP)
        first = self.runtime.status().pid
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions"])
        self.generate(policy=MemoryPolicy.SLEEP)
        self.assertFalse(self.runtime.memory_control(MemoryControl.SLEEP).changed)
        self.generate(policy=MemoryPolicy.UNLOAD)
        self.assertIs(self.runtime.status().models[0].phase, ModelPhase.UNLOADED)
        self.generate()
        self.assertEqual(self.install.starts(), [str(first)])
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/v1/chat/completions", "/sleep",
                                         "/wake", "/v1/chat/completions", "/v1/unload", "/v1/load",
                                         "/v1/chat/completions", "/sleep"])

    def test_b4b_b04_keep_on_failure_still_recovers(self):
        self.install.behavior("b2_wrong_model")
        with self.assertRaises(BasaltError) as failure:
            self.generate(policy=MemoryPolicy.KEEP)
        self.assertIs(failure.exception.code, ErrorCode.RESPONSE)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])

    def test_b4b_preparation_failure_never_dispatches_first_load(self):
        def shortfall(*, waking, **kwargs):
            self.assertFalse(waking)
            raise BasaltError(ErrorCode.VRAM, "fixture cannot attribute target context")

        self.memory.prepare = shortfall
        with self.assertRaisesRegex(BasaltError, "cannot attribute"):
            self.generate()
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.install.starts(), [])
        self.assertFalse((self.install.root / "last_launch").exists())

    def test_b4b_dispatch_rechecks_ram_after_listener_verification(self):
        def shortfall(pid):
            raise BasaltError(ErrorCode.RAM, "fixture RAM changed before dispatch")

        self.memory.confirm_admission = shortfall
        with self.assertRaisesRegex(BasaltError, "RAM changed before dispatch"):
            self.generate()
        self.assertEqual(self.routes(), [])

    def test_b4b_r02_post_registration_rechecks_child_and_shares_admission(self):
        observations = []

        def prepare(*, waking, leader, deadline, check, admission):
            observations.append((leader, deadline, admission))
            if leader is not None:
                raise BasaltError(ErrorCode.RAM, "fixture child RAM budget is insufficient")

        self.memory.prepare = prepare
        with self.assertRaisesRegex(BasaltError, "child RAM budget"):
            self.generate()
        self.assertIsNone(observations[0][0])
        self.assertEqual(observations[1][0], int(self.install.starts()[0]))
        self.assertLessEqual(observations[0][1], observations[1][1])
        self.assertIs(observations[0][2], observations[1][2])
        self.assertEqual(self.routes(), [])

    def test_b4b_r02_hold_restart_rechecks_before_new_spawn(self):
        self.install.behavior("b2_no_ram")
        self.generate()
        before = self.routes()
        first_pid, = self.install.starts()

        def prepare(*, waking, leader, **kwargs):
            self.assertIsNone(leader)
            self.assertFalse(waking)
            raise BasaltError(ErrorCode.RAM, "fixture cannot afford restart")

        self.memory.prepare = prepare
        with self.assertRaisesRegex(BasaltError, "cannot afford restart"):
            self.generate()
        self.assertEqual(self.install.starts(), [first_pid])
        self.assertEqual(self.routes(), before)
        self.assertIsNone(self.runtime.status().pid)

    def test_b4b_r02_exit_during_readiness_reaps_old_owner_before_new_preflight(self):
        self.generate(policy=MemoryPolicy.KEEP)
        old = self.runtime._child
        original_alive = old.alive
        calls = 0

        def disappears_during_readiness():
            nonlocal calls
            calls += 1
            return calls != 2 and original_alive()

        replacement = GPUStub([])
        first_release = self.memory.released

        def preflight(*, waking, leader, **kwargs):
            if leader is None:
                self.assertEqual(release.call_count, 1)
                self.assertFalse(Path(f"/proc/{old.pid}").exists())

        replacement.prepare = preflight
        factory = Mock(return_value=replacement)
        with (patch.object(old, "alive", side_effect=disappears_during_readiness),
              patch.object(self.memory, "released", wraps=first_release) as release,
              patch.object(self.runtime, "_memory_factory", factory)):
            self.generate(policy=MemoryPolicy.KEEP)
        factory.assert_called_once()
        self.assertEqual(len(self.install.starts()), 2)
        self.assertIs(self.runtime._gpu_owner[1], replacement)

    def test_r01b_probe_cleanup_fault_blocks_spawn_and_future_load(self):
        self.memory.prepare = Mock(side_effect=ProbeRecoveryError())
        with self.assertRaises(ProbeRecoveryError):
            self.generate()
        self.runtime.stop()
        with self.assertRaises(ProbeRecoveryError):
            self.generate()
        self.memory.prepare.assert_called_once()
        self.assertEqual(self.install.starts(), [])
        self.assertEqual(self.routes(), [])

    def test_r01b_rejected_cold_fallback_budget_prevents_wake(self):
        self.generate()
        self.assertIn("/sleep", self.routes())
        self.memory.confirm_admission = Mock(side_effect=BasaltError(ErrorCode.VRAM, "cold fallback budget is short"))
        with self.assertRaisesRegex(BasaltError, "cold fallback budget"):
            self.generate()
        self.memory.confirm_admission.assert_called_once()
        self.assertNotIn("/wake", self.routes())
        self.assertEqual(self.routes().count("/v1/load"), 1)
