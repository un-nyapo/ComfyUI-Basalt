"""A real child/listener with the Basalt CPU-free read contract for B-1 tests."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def sample_response(route, model="sample", *, startup="ready", failed=False, phase="unloaded"):
    registering = startup == "starting"
    state = {"state": startup, "total": 1, "checked": int(not registering),
             "failed": [{"model": model, "error": "test refusal"}] if failed else []}
    row = {"id": model, "status": {"value": "starting" if registering else "failed" if failed else phase},
           "architecture": {"input_modalities": ["text"]}, "reasoning": {"supported_efforts": ["low"]}}
    loaded, loading, asleep = phase in ("loaded", "asleep"), phase == "loading", phase == "asleep"
    if not registering:
        row["asleep"] = asleep
    if asleep:
        row["status"]["value"] = "loaded"
    if route == "/health":
        if registering:
            return 503, {"service": "basalt", "status": "starting", "api_key": True, "startup": state}
        return 200, {"service": "basalt", "status": "ok", "api_key": True, "model": model,
                     "loaded": loaded, "loading": loading, "images": False}
    if route == "/v1/status":
        body = {"service": "basalt", "startup": state, "models": [row]}
        if not registering:
            body.update(model=model, loaded=loaded, loading=loading, asleep=asleep, external_sleep=False)
        return 200, body
    if route == "/v1/models":
        return 200, {"object": "list", "data": [row], "models": [row]}
    if route == "/openapi.json":
        return 200, {"openapi": "3.1.0", "paths": {"/v1/models": {"get": {}}, "/sleep": {"post": {}}}}
    if route == "/props":
        return 200, {"basalt": {"capabilities": ["logprobs"]}}
    return 404, {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--lazy", required=True, action="store_true")
    parser.add_argument("--api-key-file", required=True, type=Path)
    args = parser.parse_args()
    behavior = (Path.cwd() / "behavior").read_text().strip()
    token = args.api_key_file.read_text().strip()
    model = json.loads(args.config.read_text())["models"][0]["alias"]
    meta = {
        "pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv,
        "python": sys.executable, "prefix": sys.prefix,
        "launch": str(args.config), "key_file": str(args.api_key_file),
        "env": {key: os.environ.get(key) for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
                                                    "CUDA_VISIBLE_DEVICES", "LD_LIBRARY_PATH", "PYTHONNOUSERSITE")},
    }
    (Path.cwd() / "last_launch").write_text(json.dumps(meta))
    with (Path.cwd() / "starts").open("a") as stream:
        print(os.getpid(), file=stream)
    if behavior == "exit":
        return 7
    if behavior == "no_listener":
        signal.pause()
        return 0
    if behavior == "late_bind":
        time.sleep(0.3)
    if behavior == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if behavior == "exit_on_term":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if behavior == "descendant":
        # Deliberately leave a real same-session descendant which exits by itself.
        descendant = """
import time
from pathlib import Path
for _ in range(300):
    if Path("release_descendant").exists():
        break
    time.sleep(0.05)
"""
        subprocess.Popen([sys.executable, "-c", descendant], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    print(token, flush=True)
    if behavior == "flood":
        print("x" * (1024 * 1024), file=sys.stderr, flush=True)
    probes = 0

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal probes
            route = self.path
            authorization = self.headers.get("Authorization")
            if route == "/health":
                probes += 1
            if route in ("/v1/status", "/v1/models", "/props") and behavior != "no_auth":
                if not authorization or (authorization != "Bearer " + token and behavior != "any_key") or (
                    authorization == "Bearer " + token and behavior == "wrong_key"
                ):
                    return self.reply(401, {"error": token})
            start = "ready"
            if behavior in ("starting", "hold") and (behavior == "hold" or probes <= 2):
                start = "starting"
            code, body = sample_response(route, model, startup=start, failed=behavior == "failed")
            if behavior == "starting":
                if probes == 1 and route in ("/v1/status", "/v1/models"):
                    code, body = 503, {"error": {"type": "server_error"}}
                elif probes == 2 and route == "/health":
                    code, body = sample_response(route, model)
            if behavior == "non_basalt" and route == "/health":
                body["service"] = "other"
            if behavior == "contradiction" and route == "/v1/status":
                body["loading"] = True
            if behavior == "invalid_json" and route == "/v1/status":
                body = b""
            if behavior == "missing_optional" and route in ("/openapi.json", "/props"):
                code, body = 404, {}
            if behavior == "missing_flags" and route == "/v1/status":
                body.pop("loaded", None)
            self.reply(code, body)

        def reply(self, code, body):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer((args.host, args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
