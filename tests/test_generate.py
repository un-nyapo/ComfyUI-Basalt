import dataclasses
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import chat_payload, chat_result
from basalt_bridge.integration.http import BasaltClient, PostRoute
from basalt_bridge.integration.memory import GPU, _physical_gpu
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

    def test_external_explicit_policies_and_operations(self):
        def reply(path, key):
            if path == PostRoute.CHAT.value:
                return 200, {"object": "chat.completion", "id": "explicit-auto", "model": "sample",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "text"},
                                          "finish_reason": "stop"}]}, {}
            return (*sample_response(path, "sample"), {})

        with http_server(reply) as (port, requests):
            runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}"),
                              timing=FAST, processes=object(), memory=None)
            payload = self.payload()
            for policy in (MemoryPolicy.KEEP, MemoryPolicy.SLEEP, MemoryPolicy.UNLOAD):
                with self.assertRaisesRegex(BasaltError, "External"):
                    runtime.generate(dataclasses.replace(self.model, memory_policy=policy), payload,
                                     refresh=None, interrupt=lambda: None)
            for action in MemoryControl:
                with self.assertRaisesRegex(BasaltError, "External"):
                    runtime.memory_control(action)
            self.assertEqual(requests, [])
            self.assertEqual(runtime.generate(self.model, payload, refresh=None, interrupt=lambda: None), ("text", "", False))
            self.assertEqual([route for method, route, _ in requests if method == "POST"], [PostRoute.CHAT.value])

    def test_b05_gpu_mapping_uses_uuid_and_visibility(self):
        gpu0 = GPU(0, "gpu-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "0000:32:00.0", 16000, 10000)
        gpu1 = GPU(1, "gpu-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "0000:4a:00.0", 16000, 10000)
        self.assertEqual(_physical_gpu((gpu0, gpu1), 0, "1,0"), gpu1)
        self.assertEqual(_physical_gpu((gpu0, gpu1), 0, "GPU-aaaa"), gpu0)
        with self.assertRaises(BasaltError):
            _physical_gpu((gpu0, gpu1), 0, "-1")


class GPUStub:
    def __init__(self, events, *, sleep=True, released=True):
        self.events = events
        self.sleep = sleep
        self.is_released = released

    def recheck(self, *, waking, check):
        check()

    def prepare(self, *, waking, check):
        self.events.append(("prepare", waking))

    def used(self, pid):
        return 0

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
                               memory=lambda *args: self.memory)
        self.addCleanup(self.runtime.stop)

    def routes(self):
        path = self.install.root / "operations"
        return [json.loads(line)[0] for line in path.read_text().splitlines()] if path.exists() else []

    def generate(self, model=None, interrupt=lambda: None, policy=None, publish=None):
        model = model or self.install.model
        if policy is not None:
            model = dataclasses.replace(model, memory_policy=policy)
        payload = chat_payload(model, "", "prompt", 128, {"sampling_mode": "model_default"}, 0)
        return self.runtime.generate(model, payload, refresh=lambda: model, interrupt=interrupt, publish=publish)

    def test_acceptance_log_tracks_gpu_return_after_policy_switch(self):
        from tools.b2_acceptance.operations import OperationLog

        with self.assertLogs("basalt_bridge.runtime", level="INFO") as captured:
            self.generate(policy=MemoryPolicy.KEEP)
            self.generate(policy=MemoryPolicy.AUTO)
        log = OperationLog(self.install.root / "runtime.log")
        log.path.write_text("\n".join(captured.output) + "\n", encoding="utf-8")
        self.assertEqual(log.scan(final=True)["issues"], [])
        self.assertEqual([r["fields"] for r in log.records if r["kind"] == "control"],
                         [["/v1/load", "200"], ["/sleep", "200"]])
        self.assertEqual([r["fields"][2:] for r in log.records if r["kind"] == "returned"],
                         [["Asleep", "True"]])

    def test_b06_sleep_before_output_same_config_wake(self):
        self.assertEqual(self.generate(), ("  <tag>本文 ", " thought ", False))
        initial = self.runtime.status()
        self.assertTrue(initial.external_sleep)
        self.assertEqual(self.events[0], ("prepare", False))
        self.assertEqual(self.events[-1][0], "release")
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
        self.assertEqual(self.events.count(("prepare", False)), 2)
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

        def shortfall(*, waking, check):
            self.assertTrue(waking)
            raise BasaltError(ErrorCode.UNSUPPORTED, "RAM after preparation is insufficient.")

        self.memory.prepare = shortfall
        with self.assertRaisesRegex(BasaltError, "RAM after preparation"):
            self.generate()
        self.assertEqual(self.routes(), previous)

    def test_cold_start_rechecks_before_load_without_repeating_eviction(self):
        self.memory.recheck = Mock(side_effect=BasaltError(ErrorCode.UNSUPPORTED, "RAM changed"))
        with self.assertRaisesRegex(BasaltError, "RAM changed"):
            self.generate()
        self.assertEqual(self.events.count(("prepare", False)), 1)
        self.memory.recheck.assert_called_once()
        self.assertEqual(self.routes(), [])

    def test_same_plan_awake_reuses_without_prepare_or_load(self):
        model = self.install.model
        self.runtime.ensure_ready(model)
        client = self.runtime._managed_client(self.runtime._child)
        self.runtime._control(client, PostRoute.LOAD, {"model": model.model_id}, "loaded", 1)
        self.generate()
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])
        self.assertEqual([name for name, _ in self.events], ["release"])

    def test_wake_internal_reload_and_lost_response_never_redispatch(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                self.runtime.stop()
                self.install.behavior("b2_wake_reload_lost" if lost else "b2_wake_reload")
                self.generate()
                start = len(self.routes())
                if lost:
                    with self.assertRaises(BasaltError):
                        self.generate()
                else:
                    self.generate()
                expected = ["/wake", "/sleep"] if lost else ["/wake", "/v1/chat/completions", "/sleep"]
                self.assertEqual(self.routes()[start:], expected)
        self.assertEqual((self.install.root / "internal_reloads").read_text().splitlines(), ["sample"] * 2)

    def test_insufficient_headroom_unloads_without_sleep(self):
        self.memory.sleep = False
        self.generate()
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/v1/unload"])
        self.assertEqual(self.events[-1][0], "release")

    def test_interrupt_during_return_suppresses_output_after_release(self):
        def interrupt():
            if self.events and self.events[-1][0] == "release":
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.generate(interrupt=interrupt)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])
        self.assertTrue(self.runtime.status().external_sleep)

    def test_reentrant_generate_rejected_without_waiting_for_own_lock(self):
        def prepare(**kwargs):
            with self.assertRaises(BasaltError) as error:
                self.generate()
            self.assertEqual(error.exception.code, ErrorCode.CONFLICT)
        self.memory.prepare = prepare
        self.generate()
        self.assertEqual(len(self.install.starts()), 1)

    def test_expired_preparation_never_starts_child(self):
        self.runtime._timing = dataclasses.replace(self.runtime._timing, load=0)
        with self.assertRaises(BasaltError) as error:
            self.generate()
        self.assertIs(error.exception.code, ErrorCode.DEADLINE)
        self.assertFalse(self.events)
        self.assertFalse(self.install.starts())

    def test_status_after_child_exit_retains_unverified_gpu_owner(self):
        self.generate()
        child = self.runtime._child
        self.memory.is_released = False
        try:
            with patch.object(child, "alive", return_value=False):
                self.runtime.status()
            with self.assertRaises(BasaltError) as error:
                self.generate()
            self.assertEqual(error.exception.code, ErrorCode.STOP)
            self.assertEqual(len(self.install.starts()), 1)
        finally:
            self.memory.is_released = True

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

    def test_explicit_unload_and_shutdown_do_not_check_floor(self):
        self.generate(policy=MemoryPolicy.KEEP)
        self.memory.can_sleep = Mock(side_effect=AssertionError("unexpected Sleep check"))
        self.assertTrue(self.runtime.memory_control(MemoryControl.UNLOAD).changed)
        self.assertFalse(self.runtime.memory_control(MemoryControl.UNLOAD).changed)
        self.assertTrue(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
        self.assertFalse(self.runtime.memory_control(MemoryControl.SHUTDOWN).changed)
        self.memory.can_sleep.assert_not_called()

    def test_explicit_sleep_failure_distinct_from_recovery(self):
        self.install.behavior("b2_no_ram")
        self.generate(policy=MemoryPolicy.KEEP)
        with self.assertRaisesRegex(BasaltError, "Separate GPU recovery succeeded"):
            self.runtime.memory_control(MemoryControl.SLEEP)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep", "/v1/unload"])
        self.assertIs(self.runtime.status().models[0].phase, ModelPhase.UNLOADED)

    def test_shutdown_race_and_cache(self):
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

    def test_shutdown_cancel_and_unverified_recovery(self):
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

    def test_four_policies_share_effective_plan(self):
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

    def test_keep_on_failure_still_recovers(self):
        self.install.behavior("b2_wrong_model")
        with self.assertRaises(BasaltError) as failure:
            self.generate(policy=MemoryPolicy.KEEP)
        self.assertIs(failure.exception.code, ErrorCode.RESPONSE)
        self.assertEqual(self.routes(), ["/v1/load", "/v1/chat/completions", "/sleep"])

    def test_keep_reuse_and_switch_to_each_release_policy(self):
        for policy, route in [(MemoryPolicy.AUTO, "/sleep"), (MemoryPolicy.SLEEP, "/sleep"),
                              (MemoryPolicy.UNLOAD, "/v1/unload")]:
            with self.subTest(policy=policy):
                self.runtime.stop()
                start = len(self.routes())
                prepares = len(self.events)
                keep = dataclasses.replace(self.install.model, memory_policy=MemoryPolicy.KEEP)
                self.generate(keep)
                pid = self.runtime.status().pid
                self.generate(keep)
                self.generate(dataclasses.replace(keep, memory_policy=policy))
                self.assertEqual(self.runtime.status().pid, pid)
                self.assertEqual(self.events[prepares:], [("prepare", False), ("release", pid)])
                self.assertEqual(self.routes()[start:], ["/v1/load", *([PostRoute.CHAT.value] * 3), route])

    def test_keep_plan_change_verifies_old_owner_before_preparing(self):
        self.generate(policy=MemoryPolicy.KEEP)
        pid = self.runtime.status().pid
        self.generate(dataclasses.replace(self.install.model, max_context=4096), policy=MemoryPolicy.KEEP)
        self.assertEqual(self.events, [("prepare", False), ("release", pid), ("prepare", False)])
        self.assertNotEqual(self.runtime.status().pid, pid)

    def test_explicit_release_refusal_never_publishes_recovery_as_success(self):
        for policy, behavior, code, routes in (
            (MemoryPolicy.SLEEP, "b2_no_ram", ErrorCode.RAM, ["/sleep", "/v1/unload"]),
            (MemoryPolicy.UNLOAD, "b2_unload_busy", ErrorCode.CONFLICT, ["/v1/unload", "/sleep"]),
            (MemoryPolicy.UNLOAD, "b2_stays_awake", ErrorCode.STOP, ["/v1/unload", "/sleep"]),
        ):
            with self.subTest(policy=policy, behavior=behavior):
                self.runtime.stop()
                self.install.behavior(behavior)
                start = len(self.routes())
                publish = Mock()
                with self.assertRaisesRegex(BasaltError, "Separate GPU recovery succeeded") as error:
                    self.generate(policy=policy, publish=publish)
                self.assertIs(error.exception.code, code)
                publish.assert_not_called()
                self.assertEqual(self.routes()[start:], ["/v1/load", PostRoute.CHAT.value, *routes])
                self.assertEqual(self.events[-1][0], "release")

    def test_idle_timeout_before_explicit_release_recovers_only_own_generation(self):
        observe = self.runtime._release_state
        timeout = BasaltError(ErrorCode.DEADLINE, "busy")
        with patch.object(self.runtime, "_release_state", wraps=observe, side_effect=[timeout, DEFAULT, DEFAULT]):
            with self.assertRaisesRegex(BasaltError, "Separate GPU recovery succeeded"):
                self.generate(policy=MemoryPolicy.SLEEP)
        self.assertEqual(self.routes(), ["/v1/load", PostRoute.CHAT.value, "/v1/unload"])
        self.generate(policy=MemoryPolicy.KEEP)
        before = self.routes()
        with patch.object(self.runtime, "_release_state", side_effect=timeout):
            with self.assertRaisesRegex(BasaltError, "busy"):
                self.runtime.memory_control(MemoryControl.SLEEP)
        self.assertEqual(self.routes(), before)
        self.assertIsNotNone(self.runtime.status().pid)

    def test_explicit_sleep_lost_reply_reconciles_without_retry(self):
        self.install.behavior("b2_sleep_lost")
        self.generate(policy=MemoryPolicy.SLEEP)
        self.assertTrue(self.runtime.status().external_sleep)
        self.assertEqual(self.routes(), ["/v1/load", PostRoute.CHAT.value, "/sleep"])

    def test_control_on_registered_child_uses_selected_gpu(self):
        self.runtime.ensure_ready(self.install.model)
        with patch.object(self.runtime, "_memory_factory", return_value=self.memory) as factory:
            self.assertFalse(self.runtime.memory_control(MemoryControl.SLEEP).changed)
        self.assertEqual(factory.call_args.args[0], self.install.model.gpu)
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.events[-1][0], "release")

    def test_keep_listener_loss_during_publication_stops_owned_child(self):
        def publish(answer):
            self.runtime._child.verify_listener = lambda: False
            return answer

        with self.assertRaises(BasaltError) as error:
            self.generate(policy=MemoryPolicy.KEEP, publish=publish)
        self.assertEqual(error.exception.code, ErrorCode.OWNERSHIP)
        self.assertEqual(self.routes(), ["/v1/load", PostRoute.CHAT.value])
        self.assertIsNone(self.runtime.status().pid)
        self.assertEqual(self.events[-1][0], "release")

    def test_control_interrupt_during_publication_withholds_passthrough(self):
        self.generate(policy=MemoryPolicy.KEEP)
        ready = threading.Event()

        def interrupt():
            if ready.is_set():
                raise KeyboardInterrupt

        def publish(result):
            ready.set()
            return "withheld"

        with self.assertRaises(KeyboardInterrupt):
            self.runtime.memory_control(MemoryControl.SLEEP, interrupt=interrupt, publish=publish)
        self.assertTrue(self.runtime.status().external_sleep)
        self.assertEqual(self.events[-1][0], "release")
