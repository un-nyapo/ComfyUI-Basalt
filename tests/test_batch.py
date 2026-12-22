import base64
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import MAX_SEED, chat_payload, chat_result
from basalt_bridge.integration.http import PostRoute, prepare_chat
from basalt_bridge.integration.images import EncodedImage
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, MemoryControl, MemoryPolicy, Mode, ModelSpec, Phase

from .fake_basalt import sample_response
from .support import FAST, Installation, http_server
from .test_generate import GPUStub
from .test_runtime import wait_until

CHAT = PostRoute.CHAT.value
IMAGES = tuple(EncodedImage(bytes([color]), 1) for color in (1, 2, 3))


def no_interrupt():
    pass


def payload_for(model, seed=MAX_SEED, sampling="model_default"):
    return chat_payload(model, "system", "Describe this image.", 32, {"sampling_mode": sampling}, seed)


class ChatUnicodeTests(unittest.TestCase):
    def test_valid_text_and_reasoning_preserved_and_surrogates_rejected(self):
        message = {"role": "assistant", "content": "  日本語 🌍 e\u0301", "reasoning_content": "<think>α</think> "}
        reply = {"id": "chat-one", "object": "chat.completion", "model": "sample",
                 "choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
        self.assertEqual(chat_result(200, reply, "sample"), (message["content"], message["reasoning_content"], False))
        for field, surrogate in (("content", 0xD800), ("reasoning_content", 0xDFFF)):
            with self.subTest(field=field), patch.dict(message, {field: chr(surrogate)}):
                with self.assertRaisesRegex(BasaltError, "invalid UTF-8") as failure:
                    chat_result(200, reply, "sample")
                self.assertEqual(failure.exception.code, ErrorCode.RESPONSE)


class ManagedBatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.install = Installation(Path(directory.name))
        self.install.behavior("b2_batch")
        self.events = []
        self.memory = GPUStub(self.events)
        self.runtime = Runtime(self.install.config(), timing=replace(FAST, load=2, generate=3, park=1, settle=2),
                               memory=lambda *args: self.memory)
        self.addCleanup(self.runtime.stop)

    def batch(self, seed=MAX_SEED, images=IMAGES, interrupt=no_interrupt, refresh=None, policy=MemoryPolicy.AUTO, publish=None):
        model = replace(self.install.model, memory_policy=policy)
        return self.runtime.generate_batch(model, payload_for(model, seed), images=images,
                                           refresh=refresh or (lambda: model), interrupt=interrupt,
                                           publish=publish)

    def records(self):
        path = self.install.root / "operations"
        return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []

    def routes(self):
        return [route for route, _ in self.records()]

    def test_frame_order_seed_wrap_and_one_gpu_acquire_and_return_per_batch(self):
        prepared_at = []

        def observe_encoding(png):
            prepared_at.append(self.routes().count(CHAT))
            return base64.b64encode(png)

        with patch("basalt_bridge.integration.http.base64", wraps=base64) as encoder:
            encoder.b64encode.side_effect = observe_encoding
            result = self.batch()
        self.assertEqual(prepared_at, [0, 1, 2])
        expected = [MAX_SEED, 0, 1]
        self.assertEqual(result, [(f"frame {s}", f"thought {s}", s == 0) for s in expected])
        chats = [payload for route, payload in self.records() if route == CHAT]
        self.assertEqual([p["seed"] for p in chats], expected)
        self.assertEqual([p["messages"][0]["role"] for p in chats], ["system"] * 3)
        self.assertEqual([len(p["messages"]) for p in chats], [2, 2, 2])
        self.assertEqual(self.routes(), ["/v1/load", CHAT, CHAT, CHAT, "/sleep"])
        self.assertEqual(self.events, [("prepare", False), ("release", int(self.install.starts()[0]))])
        self.assertEqual(self.batch(7, IMAGES[:1]), [("frame 7", "thought 7", False)])
        self.assertEqual(self.routes()[5:], ["/wake", CHAT, "/sleep"])
        self.assertEqual(len(self.install.starts()), 1)

    def test_each_policy_applies_once_to_the_complete_batch(self):
        for policy, after in [(MemoryPolicy.KEEP, []), (MemoryPolicy.SLEEP, ["/sleep"]),
                              (MemoryPolicy.UNLOAD, ["/v1/unload"]), (MemoryPolicy.AUTO, ["/sleep"])]:
            with self.subTest(policy=policy):
                self.runtime.stop()
                start = len(self.routes())
                self.assertEqual(len(self.batch(policy=policy)), 3)
                self.assertEqual(self.routes()[start:], ["/v1/load", CHAT, CHAT, CHAT, *after])

    def test_control_waits_for_keep_batch_publication(self):
        publishing = threading.Event()
        resume = threading.Event()
        waiting = threading.Event()

        def publish(answers):
            publishing.set()
            self.assertTrue(resume.wait(5))
            return answers

        with ThreadPoolExecutor(max_workers=2) as pool:
            batch = pool.submit(self.batch, policy=MemoryPolicy.KEEP, publish=publish)
            self.assertTrue(publishing.wait(8))
            control = pool.submit(self.runtime.memory_control, MemoryControl.UNLOAD, interrupt=waiting.set)
            try:
                self.assertTrue(waiting.wait(3))
                self.assertFalse(control.done())
                self.assertEqual(self.routes(), ["/v1/load", CHAT, CHAT, CHAT])
            finally:
                resume.set()
            self.assertEqual(len(batch.result(timeout=5)), 3)
            self.assertTrue(control.result(timeout=5).changed)
        self.assertEqual(self.routes(), ["/v1/load", CHAT, CHAT, CHAT, "/v1/unload"])

    def test_second_frame_size_rejected_before_base64_process_or_gpu(self):
        large = EncodedImage(b"x" * 100, 1)
        first = prepare_chat(payload_for(self.install.model), IMAGES[:1], 1024, no_interrupt)
        with (
            patch("basalt_bridge.integration.http.MAX_VISION_BODY", len(first.body)),
            patch("basalt_bridge.integration.http.base64", wraps=base64) as encoder,
            self.assertRaisesRegex(BasaltError, "UTF-8 JSON"),
        ):
            self.batch(images=(IMAGES[0], large))
        encoder.b64encode.assert_not_called()
        self.assertEqual(self.install.starts(), [])
        self.assertEqual(self.events, [])
        for images in ((), IMAGES * 6):
            with self.assertRaisesRegex(BasaltError, "between 1 and 16"):
                self.batch(images=images)

    def test_second_frame_failure_stops_and_releases_then_next_batch_can_run(self):
        self.install.behavior("b2_batch_fail_second")
        with self.assertRaisesRegex(BasaltError, "HTTP 400"):
            self.batch()
        self.assertEqual(self.routes(), ["/v1/load", CHAT, CHAT, "/sleep"])
        self.assertEqual(self.events[-1][0], "release")
        self.assertEqual(len(self.batch()), 3)
        self.assertEqual(self.routes()[4:], ["/wake", CHAT, CHAT, CHAT, "/sleep"])

    def test_invalid_utf8_second_frame_stops_and_releases_before_recovery(self):
        self.install.behavior("b2_batch_invalid_utf8")
        with self.assertRaisesRegex(BasaltError, "invalid UTF-8") as failure:
            self.batch()
        self.assertEqual(failure.exception.code, ErrorCode.RESPONSE)
        self.assertEqual(self.routes(), ["/v1/load", CHAT, CHAT, "/sleep"])
        self.assertEqual(self.events[-1][0], "release")
        self.assertEqual(len(self.batch()), 3)
        self.assertEqual(self.routes()[4:], ["/wake", CHAT, CHAT, CHAT, "/sleep"])

    def test_interrupt_during_second_frame_keeps_exception_and_stops_remaining_chat(self):
        self.install.behavior("b2_batch_hold_second")
        cancelled = threading.Event()
        reason = KeyboardInterrupt()

        def interrupt():
            if cancelled.is_set():
                raise reason

        with ThreadPoolExecutor(1) as worker:
            pending = worker.submit(self.batch, interrupt=interrupt)
            wait_until(lambda: self.routes().count(CHAT) == 2)
            cancelled.set()
            with self.assertRaises(KeyboardInterrupt) as caught:
                pending.result(timeout=10)
        self.assertIs(caught.exception, reason)
        self.assertEqual(self.routes().count(CHAT), 2)
        self.assertEqual(self.events[-1][0], "release")
        self.assertEqual(len(self.batch(9, IMAGES[:1])), 1)

    def test_results_are_withheld_when_gpu_return_is_unverified(self):
        self.memory.is_released = False
        try:
            with self.assertRaises(BasaltError) as caught:
                self.batch()
            self.assertEqual(caught.exception.code, ErrorCode.STOP)
            self.assertEqual(self.routes().count(CHAT), 3)
            with self.assertRaisesRegex(BasaltError, "release is unverified"):
                self.batch()
            self.assertEqual(self.routes().count(CHAT), 3)
        finally:
            self.memory.is_released = True

    def test_model_change_after_first_reply_prevents_further_dispatch(self):
        model = self.install.model

        def refresh():
            return replace(model, max_context=1024) if CHAT in self.routes() else model

        with self.assertRaises(BasaltError) as caught:
            self.batch(refresh=refresh)
        self.assertEqual(caught.exception.code, ErrorCode.CONFLICT)
        self.assertEqual(self.routes(), ["/v1/load", CHAT, "/sleep"])
        self.assertEqual(self.events[-1][0], "release")


class ExternalBatchTests(unittest.TestCase):
    model = ModelSpec("sample", None, mode=Mode.EXTERNAL)

    @contextmanager
    def changing_server(self, mutation=None):
        posts = 0

        def restore():
            nonlocal mutation
            mutation = None

        def reply(path, auth):
            nonlocal posts
            changed = mutation if posts == 1 else None
            if path == "/v1/models":
                models = [{"id": "other", "architecture": {"input_modalities": ["text", "image"]}}]
                if changed != "model_removed":
                    modalities = ["text"] if changed == "vision_removed" else ["text", "image"]
                    models.append({"id": self.model.model_id, "architecture": {"input_modalities": modalities}})
                return 200, {"object": "list", "data": models}, {}
            if path == "/openapi.json":
                fields = {} if changed == "greedy_removed" else {"thinking_temperature": {"type": "number"}}
                return 200, {"components": {"schemas": {"ChatRequest": {"properties": fields}}}}, {}
            if path == CHAT:
                posts += 1
                answer = {"object": "chat.completion", "id": f"chatcmpl-{posts:024x}", "model": self.model.model_id,
                          "choices": [{"index": 0, "finish_reason": "stop", "message": {
                              "role": "assistant", "content": f"reply {posts}"}}]}
                return 200, answer, {"X-Request-Id": answer["id"]}
            status, body = sample_response(path)
            return status, body, {}

        with http_server(reply) as (port, requests):
            runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}"),
                              timing=FAST, processes=object(), memory=None)
            yield runtime, requests, restore

    def test_checks_current_capabilities_before_every_successful_chat(self):
        for mode in ("model_default", "greedy"):
            with self.subTest(mode=mode), self.changing_server() as (runtime, requests, _):
                answers = runtime.generate_batch(self.model, payload_for(self.model, sampling=mode), images=IMAGES,
                                                 refresh=None, interrupt=no_interrupt)
                self.assertEqual(answers, [(f"reply {index}", "", False) for index in range(1, 4)])
                reads = [("GET", "/v1/models")]
                if mode == "greedy":
                    reads.append(("GET", "/openapi.json"))
                self.assertEqual([(method, path) for method, path, _ in requests], (reads + [("POST", CHAT)]) * 3)

    def test_mid_batch_preflight_refusal_stops_dispatch_and_allows_fresh_run_after_restore(self):
        for change, code, message in (
            ("model_removed", ErrorCode.REGISTRATION, "no longer registered"),
            ("vision_removed", ErrorCode.UNSUPPORTED, "does not advertise image input"),
            ("greedy_removed", ErrorCode.UNSUPPORTED, "Greedy requires Basalt chat support"),
        ):
            with self.subTest(change=change), self.changing_server(change) as (runtime, requests, restore):
                greedy = change == "greedy_removed"
                payload = payload_for(self.model, sampling="greedy" if greedy else "model_default")
                with self.assertLogs("basalt_bridge.runtime", level="INFO") as logs, self.assertRaises(BasaltError) as error:
                    runtime.generate_batch(self.model, payload, images=IMAGES, refresh=None, interrupt=no_interrupt)
                self.assertEqual(error.exception.code, code)
                self.assertIn(message, error.exception.message)
                self.assertNotIn("Request ID", error.exception.message)
                self.assertIn("External chat failed before dispatch", logs.output[-1])
                self.assertEqual(runtime.status().phase, Phase.DISCONNECTED)
                reads = [("GET", "/v1/models")]
                if greedy:
                    reads.append(("GET", "/openapi.json"))
                self.assertEqual([(method, path) for method, path, _ in requests], reads + [("POST", CHAT)] + reads)
                requests.clear()
                restore()
                answers = runtime.generate_batch(self.model, payload, images=IMAGES, refresh=None, interrupt=no_interrupt)
                self.assertEqual(answers, [(f"reply {index}", "", False) for index in range(2, 5)])
                self.assertEqual([(method, path) for method, path, _ in requests], (reads + [("POST", CHAT)]) * 3)

    def test_recheck_attribution_belongs_to_the_failed_frame(self):
        model = self.model
        for fault in ("http", "empty", "invalid_text", "invalid_reasoning"):
            terminal = fault != "http"
            posts = 0

            def reply(path, auth):
                nonlocal posts
                if path == CHAT:
                    posts += 1
                    identifier = f"chatcmpl-{posts:024x}"
                    if posts == 2 and not terminal:
                        return 400, {"error": {}}, {"X-Request-Id": identifier}
                    message = {"role": "assistant", "content": "ok"}
                    if posts == 2:
                        if fault == "empty":
                            message["content"] = ""
                        elif fault == "invalid_text":
                            message["content"] = chr(0xD800)
                        elif fault == "invalid_reasoning":
                            message["reasoning_content"] = chr(0xDFFF)
                    answer = {"object": "chat.completion", "id": identifier, "model": model.model_id,
                              "choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
                    return 200, answer, {"X-Request-Id": identifier}
                status, body = sample_response(path)
                if path == "/v1/models":
                    body["data"][0]["architecture"]["input_modalities"].append("image")
                return status, body, {}

            with self.subTest(fault=fault), http_server(reply) as (port, requests):
                runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}"),
                                  timing=FAST, processes=object(), memory=None)
                with self.assertRaises(BasaltError) as caught:
                    runtime.generate_batch(model, payload_for(model), images=IMAGES, refresh=None, interrupt=no_interrupt)
                detail = caught.exception.message
                self.assertEqual(caught.exception.code, ErrorCode.RESPONSE)
                if fault.startswith("invalid_"):
                    self.assertIn("invalid UTF-8", detail)
                self.assertIn(f"chatcmpl-{2:024x}", detail)
                self.assertNotIn(f"chatcmpl-{1:024x}", detail)
                self.assertEqual(runtime.status().phase, Phase.ERROR if terminal else Phase.UNKNOWN)
                self.assertEqual([(method, path) for method, path, _ in requests],
                                 [("GET", "/v1/models"), ("POST", CHAT)] * 2 + [("GET", "/v1/status")])
