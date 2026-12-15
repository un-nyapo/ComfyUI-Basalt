import json
import os
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from basalt_bridge.integration.http import HTTPPolicy
from basalt_bridge.runtime import Timing
from basalt_bridge.config import ServerConfig
from basalt_bridge.types import ModelSpec

ROOT = Path(__file__).resolve().parents[1]
FAST = Timing(startup=3.5, observation=2.5, interval=0.03,
              terminate=0.15, kill=0.5, release=0.35, http=HTTPPolicy(0.3, 0.4, 0.7))


def write_json(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


class Installation:
    def __init__(self, root: Path):
        self.root = root
        self.binary = root / "bin" / "basalt"
        self.binary.parent.mkdir()
        self.python = root / "basalt-venv" / "bin" / "python"
        self.python.parent.mkdir(parents=True)
        self.python.symlink_to(sys.executable)
        (self.python.parent.parent / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n")
        fixture = ROOT / "tests" / "fake_basalt.py"
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[2:]\n"
            "index = args.index('--python')\n"
            "python = args[index + 1]\n"
            "del args[index:index + 2]\n"
            f"os.execv(python, [python, {str(fixture)!r}, *args])\n"
        )
        self.binary.chmod(0o700)
        self.model_file = root / "a.basalt"
        self.model_file.write_bytes(b"fake fixture")
        self.model = ModelSpec("sample", str(self.model_file), gpu=0, max_context=8192, kv="int8")
        self.behavior("ready")

    def config(self, port="auto", **kwargs):
        return ServerConfig(basalt_root=str(self.root), basalt_python=str(self.python), managed_port=port, **kwargs)

    def behavior(self, behavior):
        (self.root / "behavior").write_text(behavior)

    def metadata(self):
        return json.loads((self.root / "last_launch").read_text())

    def starts(self):
        path = self.root / "starts"
        return path.read_text().splitlines() if path.exists() else []

    def cli_env(self):
        server, model = self.root / "server.json", self.root / "test.json"
        write_json(server, {"basalt_root": str(self.root), "basalt_python": str(self.python)})
        write_json(model, {"path": str(self.model_file), "model_id": "sample"})
        return {**os.environ, "COMFYUI_BASALT_CONFIG": str(server), "COMFYUI_BASALT_TEST_CONFIG": str(model)}


@contextmanager
def http_server(reply, port=0):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.command, self.path, self.headers.get("Authorization")))
            code, contents, headers = reply(self.path, self.headers.get("Authorization"))
            body = contents if isinstance(contents, bytes) else json.dumps(contents).encode()
            self.send_response(code)
            for key, value in headers.items():
                self.send_header(key, value)
            if "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            thread.join(timeout=1)
