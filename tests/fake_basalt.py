"""A real child/listener with the Basalt GPU-free test contract."""

import argparse
import base64
import hashlib
import json
import os
import signal
import socket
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
    entry = json.loads(args.config.read_text())["models"][0]
    model = entry["alias"]
    images_enabled = entry["vision"] == "dynamic" and behavior != "b2_no_vision"
    meta = {
        "pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv,
        "python": sys.executable, "prefix": sys.prefix,
        "launch": str(args.config), "key_file": str(args.api_key_file), "vision": entry["vision"],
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
    phase = "unloaded"

    def report_gpu_phase():
        if behavior.startswith("b2_shared_"):
            Path("gpu_phase_next").write_text(f"{os.getpid()} {phase}")
            Path("gpu_phase_next").replace("gpu_phase")

    report_gpu_phase()
    hold_gpu = False
    lost_chat = False
    chat_count = 0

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
            if behavior == "b2_shared_registration":
                start = "starting"
            if behavior in ("starting", "hold") and (behavior == "hold" or probes <= 2):
                start = "starting"
            code, body = sample_response(route, model, startup=start, failed=behavior == "failed", phase=phase)
            if behavior.startswith("b2_"):
                if route in ("/health", "/v1/status"):
                    body["swap"] = None
                if route == "/health":
                    body["images"] = images_enabled
                if route == "/v1/status":
                    body.update(external_sleep=hold_gpu, activity={"in_flight": int(lost_chat)},
                                concurrency={"running": 0, "queued": 0, "preempted": 0})
                for row in body.get("models", []):
                    row["kv"] = {"supported": ["fp16", "int8"]}
                    if images_enabled:
                        row["architecture"]["input_modalities"].append("image")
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

        def do_POST(self):
            nonlocal phase, hold_gpu, lost_chat, chat_count
            if not behavior.startswith("b2_"):
                return self.reply(405, {})
            if self.headers.get("Authorization") != "Bearer " + token:
                return self.reply(401, {})
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            recorded = payload
            messages = payload.get("messages")
            if messages and (len(messages) > 2 or any(isinstance(turn["content"], list) for turn in messages)):
                turns = []
                for message in messages:
                    content = message["content"]
                    turn = {"role": message["role"]}
                    if isinstance(content, list):
                        parts = []
                        for item in content:
                            if item["type"] == "image_url":
                                prefix, data = item["image_url"]["url"].split(",", 1)
                                png = base64.b64decode(data, validate=True)
                                parts.append({"prefix": prefix, "sha256": hashlib.sha256(png).hexdigest()})
                            else:
                                parts.append({"type": item["type"]})
                        turn["content"] = parts
                    elif len(messages) > 2:
                        turn["text_sha256"] = hashlib.sha256(content.encode()).hexdigest()
                    turns.append(turn)
                recorded = payload | {"messages": turns}
            with (Path.cwd() / "operations").open("a") as stream:
                print(json.dumps([self.path, recorded]), file=stream)
            if self.path == "/v1/load" and not hold_gpu:
                if behavior == "b2_shared_allocation_error":
                    # Simulate retries underneath the same POST using actual session children.
                    for program in ("pass", "import time; time.sleep(20)"):
                        engine = subprocess.Popen([sys.executable, "-c", program])
                        if program == "pass":
                            engine.wait(timeout=3)
                        with Path("engine_attempts").open("a") as stream:
                            print(engine.pid, file=stream)

                    def stop_engine(*_):
                        engine.terminate()
                        engine.wait(timeout=1)
                        raise SystemExit(0)

                    signal.signal(signal.SIGTERM, stop_engine)
                    return self.reply(503, {"error": {"type": "server_error", "message": "CUDA out of memory"}})
                if behavior == "b2_shared_slow_load":
                    time.sleep(1.4)
                phase = "loaded"
                report_gpu_phase()
                return self.reply(200, {"status": "loaded"})
            if self.path == "/wake" and payload == {}:
                phase, hold_gpu = "loaded", False
                report_gpu_phase()
                return self.reply(200, {"status": "awake"})
            if self.path == "/sleep" and payload == {}:
                if behavior == "b2_no_ram":
                    return self.reply(503, {"status": "no ram"})
                if behavior == "b2_stays_awake":
                    return self.reply(200, {"status": "asleep"})
                phase, hold_gpu = "asleep", True
                report_gpu_phase()
                if behavior == "b2_sleep_lost":
                    return
                return self.reply(200, {"status": "asleep"})
            if self.path == "/v1/unload":
                if behavior == "b2_stays_awake":
                    return self.reply(200, {"status": "unloaded"})
                phase = "unloaded"
                report_gpu_phase()
                if behavior == "b2_no_ram":
                    hold_gpu = True
                return self.reply(200, {"status": "unloaded"})
            if self.path == "/v1/chat/completions" and phase == "loaded":
                chat_count += 1
                if behavior == "b2_shared_chat_error":
                    return self.reply(503, {"error": {"type": "server_error", "message": "CUDA out of memory"}})
                if behavior == "b2_batch_fail_second" and chat_count == 2:
                    return self.reply(400, {"error": {"message": "synthetic refusal"}})
                once = Path("chat_disconnected")
                if behavior in ("b2_disconnect", "b2_disconnect_busy") or (
                    behavior == "b2_disconnect_once" and not once.exists()
                ):
                    once.touch()
                    lost_chat = behavior == "b2_disconnect_busy"
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if behavior == "b2_pending" or (behavior == "b2_batch_hold_second" and chat_count == 2):
                    time.sleep(1.4)
                if behavior.startswith("b2_batch"):
                    seed = payload["seed"]
                    message = {"role": "assistant", "content": f"frame {seed}", "reasoning_content": f"thought {seed}"}
                    if chat_count == 2 and behavior == "b2_batch_invalid_utf8":
                        message["reasoning_content"] = chr(0xD800)
                    return self.reply(200, {"object": "chat.completion", "id": f"batch-{chat_count}",
                                           "model": model, "choices": [{
                                               "index": 0, "finish_reason": "length" if seed == 0 else "stop",
                                               "message": message,
                                           }]})
                return self.reply(200, {"object": "chat.completion", "id": "chatcmpl-mock",
                                       "model": "different" if behavior == "b2_wrong_model" else model,
                                       "choices": [{"index": 0, "finish_reason": "stop",
                                                    "message": {"role": "assistant", "content": "  <tag>本文 ",
                                                                "reasoning_content": " thought "}}]})
            return self.reply(409, {"status": "busy"})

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
