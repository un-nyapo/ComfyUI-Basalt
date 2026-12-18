"""Loopback-only External fixture for dispatch and response failures."""

import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from basalt_bridge.config import ServerConfig
from basalt_bridge.types import Mode, ModelSpec

ID = "chatcmpl-" + "a" * 24
FOREIGN = "chatcmpl-" + "b" * 24
MODEL = ModelSpec("sample", None, mode=Mode.EXTERNAL)


@contextmanager
def external_server(behavior, *, reply_id=ID, active=0, status_available=True):
    requests = []
    dispatched = threading.Event()
    release = threading.Event()
    chat_count = 0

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
                row = {"id": MODEL.model_id}
                if behavior == "second_invalid_utf8":
                    row["architecture"] = {"input_modalities": ["text", "image"]}
                self.reply({"object": "list", "data": [row]})
            elif self.path == "/v1/status" and status_available:
                self.reply({"service": "basalt", "model": MODEL.model_id,
                            "activity": {"in_flight": active}, "concurrency": {"queued": 0}})
            else:
                self.send_error(404)

        def do_POST(self):
            nonlocal chat_count
            requests.append(("POST", self.path, self.headers.get("Authorization")))
            if self.path != "/v1/chat/completions":
                self.send_error(405)
                return
            self.rfile.read(int(self.headers["Content-Length"]))
            chat_count += 1
            if behavior == "second_invalid_utf8":
                identifier = f"chatcmpl-{chat_count:024x}"
                self.reply({"object": "chat.completion", "id": identifier, "model": MODEL.model_id,
                            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                                "role": "assistant", "content": "synthetic response",
                                "reasoning_content": chr(0xD800) if chat_count == 2 else ""}}]},
                           request_id=identifier)
            elif behavior == "no_headers":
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


if __name__ == "__main__":
    # Standalone B-3 acceptance fixture. Only the second Chat is malformed.
    with external_server("second_invalid_utf8") as (config, requests, _):
        print(config.external_url, flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            for method, path, _ in requests:
                print(method, path)
