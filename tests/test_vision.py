import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import MAX_SEED, chat_payload
from basalt_bridge.integration.http import BasaltClient, HTTPPolicy, PostRoute, prepare_chat
from basalt_bridge.integration.images import EncodedImage
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, Mode, ModelSpec

from .fake_basalt import sample_response
from .support import FAST, Installation, http_server
from .test_generate import GPUStub

_IMAGES = (EncodedImage(b"fixture", 1),)


def _check():
    pass


def _payload(model, prompt="画像を比べる"):
    return chat_payload(model, "system", prompt, 1024, {"sampling_mode": "model_default"}, MAX_SEED)


class VisionRequestTests(unittest.TestCase):
    def test_wire_size_counts_utf8_escaping_and_base64(self):
        model = ModelSpec("sample", None)
        payload = _payload(model, '画像\n"')
        request = prepare_chat(payload, _IMAGES, 1, _check)
        decoded = json.loads(request.body)
        self.assertEqual(decoded["seed"], MAX_SEED)
        self.assertEqual(decoded["messages"][0], payload["messages"][0])
        self.assertEqual(decoded["messages"][-1]["content"], [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,Zml4dHVyZQ=="}},
            {"type": "text", "text": payload["messages"][-1]["content"]},
        ])
        self.assertNotIn("Zml4dHVyZQ", repr(request))
        self.assertNotIn("fixture", repr(_IMAGES[0]))
        with patch("basalt_bridge.integration.http.MAX_VISION_BODY", len(request.body)):
            self.assertEqual(request, prepare_chat(payload, _IMAGES, 1, _check))
        with patch("basalt_bridge.integration.http.MAX_VISION_BODY", len(request.body) - 1):
            with self.assertRaisesRegex(BasaltError, "UTF-8 JSON"):
                prepare_chat(payload, _IMAGES, 1, _check)
        with self.assertRaisesRegex(BasaltError, "size limit"):
            prepare_chat(payload, (), 1, _check)

    def test_image_only_and_untrusted_multipart(self):
        model = ModelSpec("sample", None)
        body = json.loads(prepare_chat(_payload(model, ""), _IMAGES, 1, _check).body)
        self.assertEqual([part["type"] for part in body["messages"][-1]["content"]], ["image_url"])
        payload = _payload(model)
        payload["messages"][-1]["content"] = [{"type": "image_url", "image_url": {"url": "remote"}}]
        with self.assertRaisesRegex(BasaltError, "must come from IMAGE"):
            prepare_chat(payload, (), 1000, _check)

    def test_large_image_upload_does_not_raise_receive_limit(self):
        model = ModelSpec("sample", None)
        request = prepare_chat(_payload(model), _IMAGES, 1, _check)
        response = b"x" * 129
        with http_server(lambda *_: (200, response, {})) as (port, requests):
            client = BasaltClient(f"http://127.0.0.1:{port}", None, HTTPPolicy(max_body=128))
            self.assertGreater(len(request.body), 128)
            with self.assertRaisesRegex(BasaltError, "excessive response size"):
                client.post(PostRoute.CHAT, request, time.monotonic() + 1)
            self.assertEqual([(method, path) for method, path, _ in requests], [("POST", PostRoute.CHAT.value)])

    def test_external_checks_the_requested_model_and_rechecks_refused_chat(self):
        model = ModelSpec("sample", None, mode=Mode.EXTERNAL)
        architecture = None

        def reply(path, key):
            if path == "/v1/models":
                _, listing = sample_response(path)
                requested = listing["data"][0]
                requested["architecture"] = architecture
                other = dict(requested, id="other", architecture={"input_modalities": ["text", "image"]})
                return 200, dict(listing, data=[requested, other]), {}
            if path == PostRoute.CHAT.value:
                return 413, {"error": {"message": "private server data"}}, {}
            return (*sample_response(path), {})

        with http_server(reply) as (port, requests):
            config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}")
            runtime = Runtime(config, timing=FAST, processes=object(), memory=None)
            for architecture in (None, {"input_modalities": ["text"]}, {"input_modalities": "image"}):
                with self.assertRaisesRegex(BasaltError, "requested External model"):
                    runtime.generate(model, _payload(model), refresh=None, interrupt=_check, images=_IMAGES)
            self.assertEqual([path for _, path, _ in requests], ["/v1/models"] * 3)
            architecture = {"input_modalities": ["text", "image"]}
            with self.assertRaises(BasaltError) as caught:
                runtime.generate(model, _payload(model), refresh=None, interrupt=_check, images=_IMAGES)
            self.assertIn("HTTP 413", str(caught.exception))
            self.assertNotIn("private server data", str(caught.exception))
            self.assertEqual([(method, path) for method, path, _ in requests[-3:]],
                             [("GET", "/v1/models"), ("POST", PostRoute.CHAT.value), ("GET", "/v1/status")])


class ManagedVisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.install = Installation(Path(directory.name))
        self.install.behavior("b2_ready")
        self.events = []
        self.memory = GPUStub(self.events)
        self.runtime = Runtime(self.install.config(), timing=replace(FAST, load=2, generate=3, park=1, settle=0.5),
                               memory=lambda *args, **kwargs: self.memory)
        self.addCleanup(self.runtime.stop)

    def generate(self, model=None, images=_IMAGES):
        model = model or self.install.model
        return self.runtime.generate(model, _payload(model), refresh=lambda: model, interrupt=_check, images=images)

    def routes(self):
        return [json.loads(line)[0] for line in (self.install.root / "operations").read_text().splitlines()]

    def test_auto_switch_and_dynamic_reuse_after_verified_return(self):
        self.generate(images=())
        self.assertEqual(self.install.metadata()["vision"], "off")
        self.generate()
        self.assertEqual(self.install.metadata()["vision"], "dynamic")
        self.generate(replace(self.install.model, vision="dynamic"), images=())
        self.assertEqual(len(self.install.starts()), 2)
        self.assertEqual(self.routes(), [
            "/v1/load", PostRoute.CHAT.value, "/sleep",
            "/v1/load", PostRoute.CHAT.value, "/sleep",
            "/wake", PostRoute.CHAT.value, "/sleep",
        ])
        self.assertEqual([event[0] for event in self.events[-2:]], ["release", "ram"])

    def test_off_and_wire_oversize_refuse_before_start_or_gpu(self):
        with self.assertRaisesRegex(BasaltError, "require Managed dynamic"):
            self.generate(replace(self.install.model, vision="off"))
        with patch("basalt_bridge.integration.http.MAX_VISION_BODY", 1):
            with self.assertRaisesRegex(BasaltError, "UTF-8 JSON"):
                self.generate()
        self.assertEqual(self.install.starts(), [])
        self.assertEqual(self.events, [])

    def test_dynamic_requires_advertised_capability_before_load(self):
        self.install.behavior("b2_no_vision")
        with self.assertRaises(BasaltError) as caught:
            self.generate()
        self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED)
        self.assertEqual(len(self.install.starts()), 1)
        self.assertFalse((self.install.root / "operations").exists())
        self.assertIsNone(self.runtime._child)

    def test_vision_result_requires_gpu_release(self):
        self.memory.is_released = False
        try:
            with self.assertRaises(BasaltError) as caught:
                self.generate()
            self.assertEqual(caught.exception.code, ErrorCode.STOP)
            self.assertEqual(self.routes().count(PostRoute.CHAT.value), 1)
        finally:
            self.memory.is_released = True
