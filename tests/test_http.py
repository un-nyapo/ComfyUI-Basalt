import os
import socket
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.integration.http import BasaltClient, HTTPPolicy, ReadRoute
from basalt_bridge.integration.process import ProcessManager
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, Mode, ModelPhase, Phase

from .fake_basalt import sample_response
from .support import FAST, http_server

KEY = "test-token-with-no-production-value"


def good_basalt(route, authorization):
    if route in ("/v1/status", "/v1/models", "/props") and authorization != "Bearer " + KEY:
        return 401, {"error": "unauthorized"}, {}
    code, body = sample_response(route, phase="asleep")
    return code, body, {}


class HTTPTests(unittest.TestCase):
    def expect_error(self, category, call, *args):
        with self.assertRaises(BasaltError) as raised:
            call(*args)
        self.assertIs(raised.exception.code, category)
        self.assertNotIn(KEY, str(raised.exception))

    def test_c15_external_read_only_success_reauth_and_observed_sleep(self):
        with http_server(good_basalt) as (port, requests):
            config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}", external_key=KEY)
            manager = Mock(spec=ProcessManager)
            runtime = Runtime(config, timing=FAST, processes=manager)
            self.assertIs(runtime.status().phase, Phase.DISCONNECTED)
            self.assertEqual(requests, [])
            state = runtime.ensure_ready()
            self.assertIs(state.phase, Phase.READY)
            self.assertIsNone(state.pid)
            self.assertEqual(state.models[0].phase, ModelPhase.ASLEEP)
            self.assertFalse(state.external_sleep)
            self.assertGreater(runtime.status().checked_at, state.checked_at)
            self.expect_error(ErrorCode.PERMISSION, runtime.stop)
            for method, path, auth in requests:
                self.assertEqual(method, "GET")
                if path in ("/v1/status", "/v1/models"):
                    self.assertEqual(auth, "Bearer " + KEY)
            self.assertEqual(manager.mock_calls, [])
            self.assertNotIn(KEY, repr(config))

    def test_c15_external_empty_read_state_never_reuses_ready(self):
        mode = "good"

        def reply(route, authorization):
            if mode == "good":
                return good_basalt(route, authorization)
            if route == "/v1/status":
                return 200, {}, {}
            return good_basalt(route, authorization)

        with http_server(reply) as (port, _):
            config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}", external_key=KEY)
            runtime = Runtime(config, timing=FAST)
            self.assertIs(runtime.ensure_ready().phase, Phase.READY)
            mode = "bad"
            state = runtime.status()
            self.assertEqual((state.phase, state.error), (Phase.UNKNOWN, ErrorCode.RESPONSE))
            self.assertIsNone(state.capabilities)
            self.assertEqual(state.models, ())

    def test_c15_external_failure_categories_and_no_os_operations(self):
        with http_server(good_basalt) as (port, requests):
            config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}",
                                  external_key="incorrect")
            manager = Mock(spec=ProcessManager)
            runtime = Runtime(config, timing=FAST, processes=manager)
            self.expect_error(ErrorCode.AUTH, runtime.ensure_ready)
            self.assertTrue(all(method == "GET" for method, _, _ in requests))
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            config = replace(config, external_url=f"http://127.0.0.1:{unused.getsockname()[1]}")
            self.expect_error(ErrorCode.UNREACHABLE, Runtime(config, timing=FAST, processes=manager).ensure_ready)
        with http_server(lambda route, auth: (404, {}, {})) as (port, requests):
            config = replace(config, external_url=f"http://127.0.0.1:{port}")
            self.expect_error(ErrorCode.UNSUPPORTED, Runtime(config, timing=FAST, processes=manager).ensure_ready)
            self.assertEqual(requests, [("GET", "/health", None)])
        self.assertEqual(manager.mock_calls, [])
        manager = ProcessManager(config)
        for method, args in ((manager.prepare, (None,)), (manager.port_candidate, ("auto",)),
                             (manager.spawn, (None, 1234)), (manager.stop, (None, 1, 1, 1))):
            self.expect_error(ErrorCode.PERMISSION, method, *args)

    def test_c16_reflected_credential_is_excluded_from_observation(self):
        def reflected(route, authorization):
            if route == "/v1/status":
                return 200, {"model": "echo-" + KEY}, {}
            return good_basalt(route, authorization)

        with http_server(reflected) as (port, _):
            cfg = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}", external_key=KEY)
            runtime = Runtime(cfg, timing=FAST)
            with self.assertLogs("basalt_bridge.runtime", "WARNING") as logs:
                self.expect_error(ErrorCode.RESPONSE, runtime.ensure_ready)
            self.assertNotIn(KEY, repr(runtime.status()))
            self.assertNotIn(KEY, "\n".join(logs.output))

    def test_http_redirect_does_not_forward_credentials(self):
        with http_server(good_basalt) as (dest_port, received):
            with http_server(lambda path, auth: (302, {}, {"Location": f"http://127.0.0.1:{dest_port}/"})) as (port, source):
                client = BasaltClient(f"http://127.0.0.1:{port}", KEY)
                self.expect_error(ErrorCode.UNSUPPORTED, client.get, ReadRoute.STATUS, time.monotonic() + 3)
                self.assertEqual(source, [("GET", "/v1/status", "Bearer " + KEY)])
                self.assertEqual(received, [])

    def test_http_ignores_proxy_and_environment_url_override(self):
        with http_server(good_basalt) as (proxy_port, received):
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            with http_server(good_basalt) as (port, asked):
                with patch.dict(os.environ, {name: proxy_url for name in (
                    "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                    "OPENAI_BASE_URL", "BASALT_BASE_URL"
                )} | {"NO_PROXY": "", "no_proxy": ""}):
                    client = BasaltClient(f"http://127.0.0.1:{port}", KEY)
                    code, _ = client.get(ReadRoute.STATUS, time.monotonic() + 3)
                    self.assertEqual(code, 200)
                self.assertEqual(asked, [("GET", "/v1/status", "Bearer " + KEY)])
                self.assertEqual(received, [])

    def test_http_bounds_length_and_rejects_bad_json(self):
        fixtures = [
            (b"x" * 100, {}),
            (b"{}", {"Content-Length": "90"}),
            (b"{}", {"Content-Length": "50"}),
            (b"", {}),
            (b"[]", {}),
            (b'{"loaded":true,"loaded":false}', {}),
        ]
        for body, headers in fixtures:
            with self.subTest(body=body[:32], headers=headers):
                with http_server(lambda route, auth: (200, body, headers)) as (port, _):
                    client = BasaltClient(f"http://127.0.0.1:{port}", KEY, HTTPPolicy(max_body=64))
                    self.expect_error(ErrorCode.RESPONSE, client.get, ReadRoute.STATUS, time.monotonic() + 2)

    def test_http_absolute_deadline_applies_to_trickled_headers_and_body(self):
        prefix = b"HTTP/1.0 200 OK\r\nContent-Length: 128\r\n\r\n"
        for header_only in (True, False):
            with self.subTest(header_only=header_only), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(2)
                deadline = threading.Event()

                def slow_response():
                    with listener.accept()[0] as connection:
                        connection.settimeout(1)
                        connection.recv(8192)
                        try:
                            if not header_only:
                                connection.sendall(prefix)
                            data = prefix if header_only else b" " * 128
                            for byte in data:
                                connection.sendall(bytes([byte]))
                                if deadline.wait(0.035):
                                    break
                        except OSError:
                            pass

                worker = threading.Thread(target=slow_response, daemon=True)
                worker.start()
                client = BasaltClient(f"http://127.0.0.1:{listener.getsockname()[1]}", None,
                                      HTTPPolicy(0.5, 0.5, 0.22))
                start = time.monotonic()
                try:
                    self.expect_error(ErrorCode.DEADLINE, client.get, ReadRoute.STATUS, start + 1.5)
                    self.assertLess(time.monotonic() - start, 0.9)
                finally:
                    deadline.set()
                    worker.join(1)

    def test_http_dns_is_bounded_by_connect_deadline(self):
        finish = threading.Event()

        def resolve(*args, **kwargs):
            finish.wait(3)
            return []

        with patch("basalt_bridge.integration.http.socket.getaddrinfo", side_effect=resolve):
            client = BasaltClient("http://acceptance.invalid", None, HTTPPolicy(0.10, 0.5, 1.0))
            start = time.monotonic()
            try:
                self.expect_error(ErrorCode.DEADLINE, client.get, ReadRoute.STATUS, start + 1.5)
                self.assertLess(time.monotonic() - start, 0.8)
            finally:
                finish.set()
