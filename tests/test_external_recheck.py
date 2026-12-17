import json
import socket
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import chat_payload
from basalt_bridge.integration.http import BasaltClient
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, Mode, ModelSpec, Phase

from .support import FAST

ID = "chatcmpl-" + "a" * 24
FOREIGN = "chatcmpl-" + "b" * 24
MODEL = ModelSpec("sample", None, mode=Mode.EXTERNAL)


class InterruptProcessingException(BaseException):
    """ComfyUI's interrupt contract, without importing torch in unittest."""


@contextmanager
def external_server(behavior, *, reply_id=ID, active=0, status_available=True):
    requests = []
    dispatched = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, *, request_id=None, length=None):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw) if length is None else length))
            if request_id:
                self.send_header("X-Request-Id", request_id)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self):
            requests.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path == "/v1/models":
                self.reply({"object": "list", "data": [{"id": MODEL.model_id}]})
            elif self.path == "/v1/status" and status_available:
                self.reply({"service": "basalt", "model": MODEL.model_id,
                            "activity": {"in_flight": active}, "concurrency": {"queued": 0}})
            else:
                self.send_error(404)

        def do_POST(self):
            requests.append(("POST", self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers["Content-Length"]))
            if behavior == "no_headers":
                dispatched.set()
                release.wait(2)
            elif behavior == "timed_body":
                self.reply(b"", request_id=ID, length=20)
                dispatched.set()
                release.wait(2)
            elif behavior == "disconnect":
                dispatched.set()
                self.connection.shutdown(socket.SHUT_RDWR)
            elif behavior == "invalid_json":
                dispatched.set()
                self.reply(b"<invalid>", request_id=ID)
            else:
                dispatched.set()
                self.reply({"object": "chat.completion", "id": reply_id, "model": MODEL.model_id,
                            "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": None}}]}, request_id=ID)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{server.server_port}",
                                  external_key="test-external-secret")
            yield config, requests, dispatched
        finally:
            release.set()
            server.shutdown()
            thread.join()


class ExternalRecheckTests(unittest.TestCase):
    def run_chat(self, config, *, interrupt=lambda: None):
        processes = Mock()
        runtime = Runtime(config, timing=replace(FAST, generate=0.22, external_recheck=0.22), processes=processes)
        payload = chat_payload(MODEL, "", "private prompt", 256, {"sampling_mode": "model_default"}, 0)
        with self.assertRaises((BasaltError, InterruptProcessingException)) as failure:
            runtime.generate(MODEL, payload, refresh=None, interrupt=interrupt)
        self.assertEqual(processes.mock_calls, [])
        return runtime, failure.exception

    def assert_requests(self, requests, *, sent=True):
        expected = [("GET", "/v1/models")]
        if sent:
            expected.extend([("POST", "/v1/chat/completions"), ("GET", "/v1/status")])
        self.assertEqual([row[:2] for row in requests], expected)
        self.assertTrue(all(row[2] == "Bearer test-external-secret" for row in requests))

    def test_r01_interrupt_keeps_exception_identity_and_aggregate_idle_is_unknown(self):
        with external_server("no_headers") as (config, requests, dispatched):
            original = InterruptProcessingException("stop this execution")

            def interrupt():
                if dispatched.is_set():
                    raise original

            with self.assertLogs("basalt_bridge.runtime", "WARNING") as logs:
                runtime, failure = self.run_chat(config, interrupt=interrupt)
            self.assertIs(failure, original)
            self.assertIs(runtime.status().phase, Phase.UNKNOWN)
            self.assertIs(runtime.status().error, ErrorCode.CANCELLED)
            self.assertIn("in_flight=0", logs.output[0])
            self.assertIn("unknown", logs.output[0])
            self.assertNotIn("test-external-secret", str(logs.output))
            self.assert_requests(requests)

    def test_r01_connect_failure_before_dispatch_never_rechecks(self):
        with external_server("invalid_json") as (config, requests, _):
            original = __import__("basalt_bridge.integration.http", fromlist=["BasaltClient"]).BasaltClient._dial

            def connect(client, deadline):
                if requests:
                    raise OSError("test dial failure")
                return original(client, deadline)

            with patch("basalt_bridge.integration.http.BasaltClient._dial", connect):
                runtime, error = self.run_chat(config)
            self.assertIs(error.code, ErrorCode.UNREACHABLE)
            self.assertNotIn("state is unknown", error.message)
            self.assertIs(runtime.status().phase, Phase.DISCONNECTED)
            self.assert_requests(requests, sent=False)

    def test_r01_disconnect_without_headers_remains_unknown(self):
        with external_server("disconnect") as (config, requests, _):
            runtime, error = self.run_chat(config)
            self.assertIs(error.code, ErrorCode.RESPONSE)
            self.assertIn("Invalid HTTP or JSON", error.message)
            self.assertIn("state is unknown", error.message)
            self.assertIs(runtime.status().phase, Phase.UNKNOWN)
            self.assert_requests(requests)

    def test_r01_timeout_after_headers_rechecks_but_header_alone_is_unknown(self):
        with external_server("timed_body") as (config, requests, _):
            runtime, error = self.run_chat(config)
            self.assertIs(error.code, ErrorCode.DEADLINE)
            self.assertIn(ID, error.message)
            self.assertIn("state is unknown", error.message)
            self.assertIs(runtime.status().phase, Phase.UNKNOWN)
            self.assert_requests(requests)

    def test_r01_malformed_json_or_mismatched_request_id_is_unknown(self):
        for behavior, reply_id in (("invalid_json", ID), ("invalid_reply", FOREIGN)):
            with self.subTest(behavior=behavior), external_server(behavior, reply_id=reply_id) as (config, requests, _):
                runtime, error = self.run_chat(config)
                self.assertIs(error.code, ErrorCode.RESPONSE)
                self.assertIn("state is unknown", error.message)
                self.assertIs(runtime.status().phase, Phase.UNKNOWN)
                self.assert_requests(requests)

    def test_r01_complete_correlated_response_is_terminal_even_with_unusable_content(self):
        with external_server("invalid_reply", active=3) as (config, requests, _):
            runtime, error = self.run_chat(config)
            self.assertIn("matching complete response", error.message)
            self.assertIn("in_flight=3", error.message)
            self.assertIs(runtime.status().phase, Phase.ERROR)
            self.assert_requests(requests)

    def test_r01_unavailable_status_still_preserves_original_failure(self):
        with external_server("disconnect", status_available=False) as (config, requests, _):
            runtime, error = self.run_chat(config)
            self.assertIn("Invalid HTTP or JSON", error.message)
            self.assertIn("Basalt status unavailable", error.message)
            self.assertIs(runtime.status().phase, Phase.UNKNOWN)
            self.assert_requests(requests)
