"""Real ComfyUI API regression for an External capability change mid-batch."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .support import ROOT, http_server, write_json
from tools.b1_acceptance import linux
from tools.b2_acceptance import api


def _exercise(upstream, directory, url, requests):
    from .upstream_cpu import _MEM_STUB
    directory = Path(directory)
    custom = directory / "custom_nodes"
    custom.mkdir()
    (custom / "ComfyUI-Basalt").symlink_to(ROOT, target_is_directory=True)
    (custom / "cpu_fixture.py").write_text(_MEM_STUB)
    config = directory / "server.json"
    write_json(config, {"mode": "external", "external_url": url})
    port = linux.loopback_candidate()
    log = directory / "comfy.log"
    with log.open("wb") as sink:
        host = subprocess.Popen([sys.executable, "-B", "main.py", "--cpu", "--disable-auto-launch",
                                 "--base-directory", str(directory), "--port", str(port)], cwd=upstream,
                                env=dict(os.environ, COMFYUI_BASALT_CONFIG=str(config)),
                                stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT)

    def call(path, data=None):
        return api.call(port, path, data)

    def ready():
        if host.poll() is not None:
            raise RuntimeError("ComfyUI exited")
        try:
            return call("/object_info/BasaltBatchGenerate")[0] == 200
        except OSError:
            return False

    def submit(graph, success):
        status, job = api.enqueue(call, graph)
        assert status == 200 and job, status
        entry = api.history(call, job, time.monotonic() + 20)
        outcome = api.result(entry)
        assert outcome["success"] == success and "2" not in outcome["cached_nodes"], outcome
        return entry.get("outputs", {}).get("3", {}).get("rows")

    try:
        assert linux.wait_for(ready, 90)
        graph = {
            "1": {"class_type": "BasaltModelLoader", "inputs": {"model": "sample"}},
            "2": {"class_type": "BasaltBatchGenerate", "inputs": {
                "model": ["1", 0], "images": ["4", 0], "system_prompt": "synthetic system",
                "prompt": "synthetic user", "max_tokens": 10, "seed": 0, "sampling_mode": "model_default"}},
            "3": {"class_type": "B3CpuBatchSink", "inputs": {
                "text": ["2", 0], "reasoning": ["2", 1], "messages": ["2", 2], "label": "batch"}},
            "4": {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": "pair"}},
        }
        assert submit(graph, False) is None and sum(method == "POST" for method, _, _ in requests) == 1
        for expected in (["reply 2", "reply 3"], ["reply 4", "reply 5"]):
            rows = submit(graph, True)
            assert [row[0] for row in rows] == expected, rows
        assert sum(method == "POST" for method, _, _ in requests) == 5
        loader = call("/object_info/BasaltModelLoader")[1]["BasaltModelLoader"]
        assert all("memory_policy" not in group for group in loader["input"].values())
        graph["1"]["inputs"]["memory_policy"] = "Auto"
        assert [row[0] for row in submit(graph, True)] == ["reply 6", "reply 7"]
        for policy in ("Keep", "Sleep", "Unload"):
            graph["1"]["inputs"]["memory_policy"] = policy
            assert submit(graph, False) is None
        control = {"1": {"class_type": "B4CpuControlSource", "inputs": {"variant": "text"}},
                   "2": {"class_type": "BasaltMemoryControl", "inputs": {"value": ["1", 0], "operation": "Shutdown"}},
                   "3": {"class_type": "B4CpuStringSink", "inputs": {"value": ["2", 0], "label": "fixture"}}}
        assert submit(control, False) is None
        assert [path for method, path, _ in requests if method == "POST"] == [api.CHAT] * 7
        print(f"External preflight refusal, no partial output, and repeat evaluation passed on {upstream}")
    except BaseException:
        print(log.read_text()[-12000:], file=sys.stderr)
        raise
    finally:
        if host.poll() is None:
            host.send_signal(signal.SIGINT)
            host.wait(timeout=30)


def run(upstream):
    posts = 0
    hide_vision_once = True


    def reply(path, auth):
        nonlocal posts, hide_vision_once
        if path == "/v1/models":
            modalities = ["text", "image"]
            if posts == 1 and hide_vision_once:
                modalities = ["text"]
                hide_vision_once = False
            return 200, {"object": "list", "data": [{"id": "sample", "architecture": {"input_modalities": modalities}}]}, {}
        if path == api.CHAT:
            posts += 1
            identifier = f"chatcmpl-{posts:024x}"
            return 200, {"object": "chat.completion", "id": identifier, "model": "sample",
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": f"reply {posts}"}}]}, {
                                          "X-Request-Id": identifier}
        return 404, {}, {}


    with http_server(reply) as (port, records), tempfile.TemporaryDirectory(prefix="external-r01-") as directory:
        _exercise(upstream, directory, f"http://127.0.0.1:{port}", records)
        assert all((method, path) in (("GET", "/v1/models"), ("POST", api.CHAT))
                   for method, path, _ in records), records
