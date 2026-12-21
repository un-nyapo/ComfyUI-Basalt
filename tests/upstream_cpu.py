"""Exercise real ComfyUI prompt validation and caching with a supervised Basalt fixture."""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.b1_acceptance import linux
from tools.b2_acceptance import api

from .support import ROOT, Installation, write_json

_MEM_STUB = r'''
import hashlib
import importlib
from pathlib import Path
import nodes
from server import PromptServer

class NoiseSink:
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING",), "noise": ("NOISE",)}}

    def execute(self, text, noise):
        return ()

class VisionFixture:
    RETURN_TYPES = ("IMAGE",)
    OUTPUT_IS_LIST = (True,)
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"fixture": (["pair", "blue", "outer", "triple", "empty"],)}}

    def execute(self, fixture):
        import torch

        pair = torch.tensor([[1., 0., 0.], [0., 1., 0.]])[:, None, None, :].expand(-1, 2, 3, -1)
        blue = torch.tensor([0., 0., 1.]).expand(1, 4, 1, 3)
        triple = torch.cat([pair, blue[0, :1].expand(1, 2, 3, 3)])
        return ({"pair": [pair], "blue": [blue], "outer": [pair, blue],
                 "triple": [triple], "empty": [pair[:0]]}[fixture],)

class BatchSink:
    OUTPUT_NODE = True
    INPUT_IS_LIST = True
    RETURN_TYPES = ()
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING",), "reasoning": ("STRING",), "messages": ("BASALT_MESSAGES",),
                             "label": ("STRING",)}}

    def execute(self, text, reasoning, messages, label):
        rows = []
        for answer, thought, turns in zip(text, reasoning, messages, strict=True):
            assert isinstance(turns, tuple)
            assert [turn.role for turn in turns] == ["system", "user", "assistant"]
            assert turns[0].text == "synthetic system"
            assert turns[1].text == "synthetic user"
            assert turns[2].text == answer and not turns[2].images
            image, = turns[1].images
            rows.append([answer, thought, hashlib.sha256(image.png).hexdigest()])
        return {"ui": {"rows": rows}, "result": ()}

CONTROL_VALUES = {}

class ControlSource:
    RETURN_TYPES = ("STRING", "INT", "BASALT_MESSAGES")
    OUTPUT_IS_LIST = (True, False, True)
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"variant": (["text", "mixed", "empty", "operations"],)}}

    def execute(self, variant):
        generator = nodes.NODE_CLASS_MAPPINGS["BasaltGenerate"]
        package = generator.__module__.rsplit(".", 1)[0]
        Message = importlib.import_module(package + ".messages").Message
        text = {"text": ["alpha", "beta"], "mixed": ["alpha", 3], "empty": [],
                "operations": ["Sleep", "Unload"]}[variant]
        messages = [(Message("user", "alpha"),), (Message("user", "beta"),)]
        CONTROL_VALUES.update(text=text, messages=messages)
        return text, 42, messages

class ControlSink:
    OUTPUT_NODE = True
    INPUT_IS_LIST = True
    RETURN_TYPES = ()
    FUNCTION = "execute"
    kind = "STRING"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"value": (cls.kind, {"forceInput": True}), "label": ("STRING",)}}

    def execute(self, value, label):
        if self.kind == "IMAGE":
            assert [tuple(t.shape) for t in value] == [(2, 2, 3, 3), (1, 4, 1, 3)]
            assert [t[:, 0, 0, :].tolist() for t in value] == [[[1., 0., 0.], [0., 1., 0.]], [[0., 0., 1.]]]
        elif label == ["interrupt"]:
            from comfy.model_management import interrupt_current_processing, throw_exception_if_processing_interrupted

            interrupt_current_processing(True)
            throw_exception_if_processing_interrupted()
        elif label == ["fixture"]:
            expected = CONTROL_VALUES["text" if self.kind == "STRING" else "messages"]
            assert len(value) == len(expected) and all(current is original for current, original in zip(value, expected))
        return {"ui": {"received": [len(value)]}, "result": ()}

class ImageControlSink(ControlSink):
    kind = "IMAGE"

class MessageControlSink(ControlSink):
    kind = "BASALT_MESSAGES"

class Memory:
    wake_mib = None

    def __init__(self, root):
        self.root = Path(root)

    def track_owner(self, pid):
        pass

    def used(self, pid):
        return 1024

    def prepare(self, *, waking, leader, deadline, check, admission=None):
        pass

    def confirm_admission(self, pid):
        pass

    def observe_load(self, pid):
        pass

    def finish_load(self, pid, *, waking):
        pass

    def remember_load(self):
        pass

    def remember_sleep(self, pid):
        pass

    def require_ram(self, leader=None):
        pass

    def can_sleep(self, pid):
        return True

    def released(self, pid, deadline):
        return not (self.root / "hold_gpu_return").exists()

def install_adapter(data):
    generator = nodes.NODE_CLASS_MAPPINGS["BasaltGenerate"]
    package = generator.__module__.rsplit(".", 1)[0]
    runtime = importlib.import_module(package + ".runtime").get_runtime()
    runtime._memory_factory = lambda *args, **kwargs: Memory(runtime.config.basalt_root)
    if runtime.config.basalt_root and not hasattr(runtime, "_cpu_original_control"):
        runtime._cpu_original_control = runtime.memory_control

        def record_control(target, **kwargs):
            with (Path(runtime.config.basalt_root) / "control_attempts").open("a") as log:
                log.write(target.value + "\n")
            return runtime._cpu_original_control(target, **kwargs)
        runtime.memory_control = record_control
        node_module = importlib.import_module(generator.__module__)
        original_validate = node_module.validate_history
        trigger = Path(runtime.config.basalt_root) / "publication_fault"

        def validate_at_publication(history):
            result = original_validate(history)
            if result and result[-1].role == "assistant" and trigger.exists():
                fault = trigger.read_text()
                trigger.unlink()
                if fault == "exception":
                    raise ValueError("synthetic result formatting failure")
                from comfy.model_management import interrupt_current_processing

                interrupt_current_processing(True)
            return result

        node_module.validate_history = validate_at_publication
    return data

PromptServer.instance.add_on_prompt_handler(install_adapter)
NODE_CLASS_MAPPINGS = {"B2CpuNoiseSink": NoiseSink, "B3CpuVisionFixture": VisionFixture, "B3CpuBatchSink": BatchSink,
                       "B4CpuControlSource": ControlSource, "B4CpuStringSink": ControlSink,
                       "B4CpuImageSink": ImageControlSink, "B4CpuMessageSink": MessageControlSink}
'''


def run(comfy, directory, chromium=None, frontend_root=None):
    from tools.b3_fixtures import IMAGE_DIR, make_graphs, make_images

    cases = directory / "cases"
    cases.mkdir()
    make_images(directory / "input" / IMAGE_DIR)
    make_graphs(cases, "test.basalt", "test.json", "test.basalt", "test.json", "sample")
    install_dir = directory / "basalt"
    install_dir.mkdir()
    installation = Installation(install_dir)
    installation.behavior("b2_ready")
    custom = directory / "custom_nodes"
    custom.mkdir()
    (custom / "ComfyUI-Basalt").symlink_to(ROOT, target_is_directory=True)
    (custom / "cpu_memory_fixture.py").write_text(_MEM_STUB)
    models = directory / "models" / "basalt"
    models.mkdir(parents=True)
    model = models / "test.basalt"
    model.symlink_to(installation.model_file)
    profile = models / "test.json"
    write_json(profile, {"version": 2, "models": [{"model": "test.basalt", "gpu": "0", "kv": "int8"}]})
    server = directory / "server.json"
    write_json(server, {"basalt_root": str(install_dir), "basalt_python": str(installation.python)})
    control = directory / "control"
    control.mkdir(mode=0o700)
    port = linux.loopback_candidate()
    env = dict(os.environ, COMFYUI_BASALT_CONFIG=str(server), COMFYUI_BASALT_TEST_SOCKET_DIR=str(control))
    log = directory / "comfy.log"
    with log.open("wb") as output:
        from tools.b1_acceptance.evidence import sha

        output.write(f"B3 acceptance Bridge SHA {sha(ROOT)}\n".encode("ascii"))
        output.flush()
        # Drive the standard cache-hit branch independently of host RAM pressure in CI.
        child = subprocess.Popen([sys.executable, "-B", "main.py", "--cpu", "--disable-auto-launch",
                                  "--cache-ram", "0", "0", "--base-directory", str(directory), "--port", str(port),
                                  *(["--front-end-root", str(frontend_root)] if frontend_root else [])],
                                 cwd=comfy, env=env, stdout=output, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL)
    try:
        def call(path, request=None):
            return api.call(port, path, request)

        def ready():
            if child.poll() is not None:
                raise RuntimeError("ComfyUI CPU test host exited")
            try:
                status, body = call("/object_info/BasaltModelLoader")
                return body.get("BasaltModelLoader") if status == 200 else None
            except OSError:
                return None

        loader = linux.wait_for(ready, 90)
        assert loader and loader["output"] == ["BASALT_MODEL"]
        generate = call("/object_info/BasaltGenerate")[1]["BasaltGenerate"]
        schema = generate["input"]["required"]
        assert schema["seed"][1] == {"default": 0, "min": 0, "max": 4294967295, "control_after_generate": "fixed"}
        assert [item["key"] for item in schema["sampling_mode"][1]["options"]] == ["model_default", "custom", "greedy"]
        assert api.legacy_generate_outputs(generate)
        assert generate["output_name"] == ["text", "reasoning", "messages"]
        assert generate["output_is_list"] == [False, False, False]
        batch = call("/object_info/BasaltBatchGenerate")[1]["BasaltBatchGenerate"]
        assert batch["input"]["required"]["images"][0] == "IMAGE"
        assert {name: spec for name, spec in batch["input"]["required"].items() if name != "images"} == schema
        assert batch["output_name"] == ["text", "reasoning", "messages"]
        assert batch["output"] == ["STRING", "STRING", "BASALT_MESSAGES"] and batch["output_is_list"] == [True] * 3
        assert batch["is_input_list"] is False
        vision_schema = loader["input"]["optional"]["vision"][1]
        assert vision_schema["options"] == ["auto", "off", "dynamic"] and vision_schema["default"] == "auto"
        memory_widget = loader["input"]["optional"]["memory_policy"][1]
        assert memory_widget["options"] == ["Auto", "Keep", "Sleep", "Unload"] and memory_widget["default"] == "Auto"
        assert generate["input"]["optional"]["images"][1]["template"]["min"] == 0
        assert not installation.starts()
        if chromium:
            from .frontend_vision import run_frontend
            run_frontend(port, chromium)

        def submit(workflow, *, mapped=False):
            status, identifier = api.enqueue(call, workflow)
            assert status == 200 and identifier, status
            outcome = api.result(api.history(call, identifier, time.monotonic() + 15))
            assert outcome["success"], outcome
            if not mapped:
                assert outcome["text_present"] and outcome["reasoning_is_string"], outcome
            return outcome

        def chat_count():
            return (install_dir / "operations").read_text().count("/v1/chat/completions")

        workflow = api.graph("test.basalt", profile="test.json")
        assert "2" not in submit(workflow)["cached_nodes"]
        assert "2" in submit(api.graph("test.basalt", profile="test.json", output="changed"))["cached_nodes"]
        assert chat_count() == 1
        graph_with_noise = api.graph("test.basalt", profile="test.json")
        graph_with_noise["5"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": 11}}
        graph_with_noise["6"] = {"class_type": "B2CpuNoiseSink", "inputs": {"text": ["2", 0], "noise": ["5", 0]}}
        assert "2" in submit(graph_with_noise)["cached_nodes"]
        graph_with_noise["5"]["inputs"]["noise_seed"] = 12
        assert "2" in submit(graph_with_noise)["cached_nodes"]
        assert chat_count() == 1
        # The graph reuses the same input signature across new node IDs.
        remapped = {}
        for key, node in workflow.items():
            remapped[str(int(key) + 10)] = dict(node, inputs={
                name: [str(int(value[0]) + 10), value[1]] if isinstance(value, list) else value
                for name, value in node["inputs"].items()
            })
        remapped["13"]["inputs"]["filename_prefix"] = "remapped"
        remapped["14"]["inputs"]["filename_prefix"] = "remapped-reasoning"
        _, job = api.enqueue(call, remapped)
        entry = api.history(call, job, time.monotonic() + 15)
        assert entry["status"]["status_str"] == "success"
        assert chat_count() == 1
        assert api.enqueue(call, api.graph("test.basalt", profile="test.json", seed=True))[0] == 400
        unsupported = api.graph("test.basalt", profile="test.json")
        unsupported["1"]["inputs"]["memory_policy"] = "Invalid"
        assert api.enqueue(call, unsupported)[0] == 400
        unsupported = api.graph("test.basalt", profile="test.json")
        unsupported["2"]["inputs"]["n"] = 2
        _, job = api.enqueue(call, unsupported)
        assert not api.result(api.history(call, job, time.monotonic() + 15))["success"]
        assert chat_count() == 1
        assert "2" not in submit(api.graph("test.basalt", profile="test.json", seed=1))["cached_nodes"]
        assert "2" not in submit(api.graph("test.basalt", profile="test.json", sampling="custom"))["cached_nodes"]
        with_stale_widget = api.graph("test.basalt", profile="test.json", seed=2)
        with_stale_widget["2"]["inputs"]["sampling_mode.temperature"] = 1.2
        assert "2" not in submit(with_stale_widget)["cached_nodes"]
        recorded = [json.loads(line) for line in (install_dir / "operations").read_text().splitlines()]
        last_chat = [payload for route, payload in recorded if route == "/v1/chat/completions"][-1]
        assert "temperature" not in last_chat
        assert chat_count() == 4
        profile.write_text(profile.read_text() + "\n")
        assert "2" not in submit(workflow)["cached_nodes"]
        assert chat_count() == 5 and len(installation.starts()) == 1
        replacement_profile = models / "replacement.json"
        profile_bytes = profile.read_bytes()
        replacement_profile.write_bytes(profile_bytes)
        replacement_profile.replace(profile)
        assert profile.read_bytes() == profile_bytes
        assert "2" not in submit(workflow)["cached_nodes"]
        assert chat_count() == 6 and len(installation.starts()) == 1
        def stop():
            subprocess.run([sys.executable, "-B", "-m", "basalt_bridge.testing", "send", "stop"], cwd=ROOT, env=env,
                           check=True, stdout=subprocess.DEVNULL, timeout=15)

        stop()
        assert "2" in submit(workflow)["cached_nodes"]
        assert chat_count() == 6 and len(installation.starts()) == 1
        replacement = install_dir / "replacement.basalt"
        replacement.write_bytes(b"new test model")
        replacement.replace(installation.model_file)
        assert "2" not in submit(workflow)["cached_nodes"]
        assert chat_count() == 7 and len(installation.starts()) == 2
        run_vision(call, submit, install_dir)
        run_batch(call, stop, installation)
        stop()
        run_history(call, installation)
        run_evidence_sample(comfy, directory, port, log, child.pid)
        run_vision_fixtures(comfy, cases, directory, port, log, child.pid)
        stop()
        from .upstream_memory_control import run_memory_control
        run_memory_control(call, installation)
        count = chat_count()
        model.unlink()
        assert api.enqueue(call, workflow)[0] == 400
        assert chat_count() == count
        print("V3 schemas, legacy API, standard cache, Vision Autogrow and Batch LIST/atomic results passed")
    except Exception:
        print(log.read_text()[-12000:], file=sys.stderr)
        raise
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=30)


def run_vision(call, submit, install_dir):
    from basalt_bridge.integration.images import encode_images
    from tests.vision_cpu import frame_batch

    def graph(*links):
        workflow = api.graph("test.basalt", profile="test.json", seed=2**32 - 1)
        workflow["5"] = {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": "pair"}}
        workflow["6"] = {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": "blue"}}
        for name, source in links:
            workflow["2"]["inputs"]["images." + name] = [source, 0]
        return workflow

    def hashes(*frames):
        return [hashlib.sha256(image.png).hexdigest()
                for image in encode_images({f"image_{i}": frame for i, frame in enumerate(frames, 1)}, lambda: None)]

    def requests():
        events = [json.loads(line) for line in (install_dir / "operations").read_text().splitlines()]
        return [payload for route, payload in events if route == "/v1/chat/completions"]

    def sent(payload):
        assert payload["seed"] == 2**32 - 1
        parts = payload["messages"][-1]["content"]
        assert parts[-1] == {"type": "text"}
        assert all(part["prefix"] == "data:image/png;base64" for part in parts[:-1])
        return [part["sha256"] for part in parts[:-1]]

    pair = frame_batch([(1, 0, 0), (0, 1, 0)], 2, 3)
    blue = frame_batch([(0, 0, 1)], 4, 1)
    first = len(requests())
    one = graph(("image_1", "6"))
    assert "2" not in submit(one)["cached_nodes"]
    assert [sent(request) for request in requests()[first:]] == [hashes(blue)]
    together = graph(("image_10", "6"), ("image_2", "5"))
    assert "2" not in submit(together)["cached_nodes"]
    assert [sent(request) for request in requests()[first + 1:]] == [hashes(pair, blue)]
    together["3"]["inputs"]["filename_prefix"] = "vision-cache"
    assert "2" in submit(together)["cached_nodes"]
    assert len(requests()) == first + 2
    swapped = graph(("image_2", "6"), ("image_10", "5"))
    assert "2" not in submit(swapped)["cached_nodes"]
    assert sent(requests()[-1]) == hashes(blue, pair)
    outer = graph(("image_1", "5"), ("image_2", "6"))
    outer["5"]["inputs"]["fixture"] = "outer"
    assert "2" not in submit(outer, mapped=True)["cached_nodes"]
    assert [sent(request) for request in requests()[first + 3:]] == [hashes(pair, blue), hashes(blue, blue)]
    invalid = graph()
    invalid["2"]["inputs"]["images.image_1"] = {"url": "fixture"}
    assert api.enqueue(call, invalid)[0] == 400
    rejected = graph(("image_1", "6"))
    rejected["1"]["inputs"]["vision"] = "off"
    rejected["2"]["inputs"]["prompt"] = "synthetic visibility marker"
    _, job = api.enqueue(call, rejected)
    entry = api.history(call, job, time.monotonic() + 15)
    assert not api.result(entry)["success"]
    errors = [event for name, event in entry["status"]["messages"] if name == "execution_error"]
    assert len(errors) == 1
    assert "synthetic visibility marker" not in errors[0]["exception_message"]
    assert errors[0]["current_inputs"]["prompt"] == ["synthetic visibility marker"]
    assert "data:image/png;base64" not in json.dumps(errors)
    assert len(requests()) == first + 5


def run_batch(call, stop, installation):
    from basalt_bridge.generation import MAX_SEED
    from basalt_bridge.integration.images import encode_batch
    from tests.vision_cpu import frame_batch

    stop()
    installation.behavior("b2_batch")

    def graph(fixture, seed=MAX_SEED):
        legacy = api.graph("test.basalt", profile="test.json", seed=seed, prompt="synthetic user")
        legacy["2"]["class_type"] = "BasaltBatchGenerate"
        legacy["2"]["inputs"].update(images=["5", 0], system_prompt="synthetic system")
        return {key: legacy[key] for key in ("1", "2")} | {
            "3": {"class_type": "B3CpuBatchSink", "inputs": {
                "text": ["2", 0], "reasoning": ["2", 1], "messages": ["2", 2], "label": "batch"}},
            "5": {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": fixture}},
        }

    def run_prompt(workflow, success=True):
        status, job = api.enqueue(call, workflow)
        assert status == 200 and job, status
        entry = api.history(call, job, time.monotonic() + 20)
        outcome = api.result(entry)
        assert outcome["success"] == success, outcome
        return entry["outputs"].get("3", {}).get("rows"), outcome["cached_nodes"]

    def operations():
        return [json.loads(line) for line in (installation.root / "operations").read_text().splitlines()]

    def assert_batch(log, pre, seeds, pngs):
        assert [route for route, _ in log] == [pre, *([api.CHAT] * len(seeds)), "/sleep"]
        for (_, chat), seed, png in zip(log[1:-1], seeds, pngs, strict=True):
            assert chat["seed"] == seed
            system, user = chat["messages"]
            assert system == {"role": "system"} and user["role"] == "user"
            assert user["content"] == [{"prefix": "data:image/png;base64", "sha256": png}, {"type": "text"}]

    def pngs(colors, height, width):
        return [hashlib.sha256(image.png).hexdigest()
                for image in encode_batch(frame_batch(colors, height, width), lambda: None)]

    def rows(seeds, images):
        return [[f"frame {seed}", f"thought {seed}", image] for seed, image in zip(seeds, images, strict=True)]

    red, green, blue = (1, 0, 0), (0, 1, 0), (0, 0, 1)
    pair = pngs([red, green], 2, 3)
    single = pngs([blue], 4, 1)
    beginning = len(operations())
    outer = graph("outer")
    assert run_prompt(outer)[0] == rows([MAX_SEED, 0, MAX_SEED], pair + single)
    log = operations()[beginning:]
    assert_batch(log[:4], "/v1/load", [MAX_SEED, 0], pair)
    assert_batch(log[4:], "/wake", [MAX_SEED], single)
    outer["3"]["inputs"]["label"] = "downstream change"
    cached_rows, cached = run_prompt(outer)
    assert "2" in cached and cached_rows == rows([MAX_SEED, 0, MAX_SEED], pair + single)
    assert operations()[beginning:] == log
    changed = graph("blue", seed=8)
    assert run_prompt(changed)[0] == rows([8], single)
    assert_batch(operations()[beginning + len(log):], "/wake", [8], single)

    length = len(operations())
    for field, value in (("seed", True), ("images", {"url": "fixture"}), ("images", None)):
        invalid = graph("pair")
        if value is None:
            del invalid["2"]["inputs"][field]
        else:
            invalid["2"]["inputs"][field] = value
        assert api.enqueue(call, invalid)[0] == 400
    for obsolete in ("image_batch_mode", "num_generations", "images.image_1"):
        invalid = graph("pair")
        invalid["2"]["inputs"][obsolete] = "fixture"
        assert run_prompt(invalid, success=False)[0] is None
    assert run_prompt(graph("empty"), success=False)[0] is None
    assert len(operations()) == length

    triple = pngs([red, green, blue], 2, 3)
    for behavior, seed in (("b2_batch_fail_second", 12), ("b2_batch_invalid_utf8", 15)):
        stop()
        installation.behavior(behavior)
        failing = graph("triple", seed=seed)
        length = len(operations())
        assert run_prompt(failing, success=False)[0] is None
        assert [route for route, _ in operations()[length:]] == ["/v1/load", api.CHAT, api.CHAT, "/sleep"]
        recovered, cached = run_prompt(failing)
        seeds = [seed, seed + 1, seed + 2]
        assert "2" not in cached and recovered == rows(seeds, triple)
        assert_batch(operations()[length + 4:], "/wake", seeds, triple)

    stop()
    installation.behavior("b2_batch_hold_second")
    interrupted = graph("triple", seed=21)
    length = len(operations())
    status, job = api.enqueue(call, interrupted)
    assert status == 200 and job
    assert linux.wait_for(lambda: sum(route == api.CHAT for route, _ in operations()[length:]) == 2, 10)
    assert call("/interrupt", {"prompt_id": job})[0] == 200
    entry = api.history(call, job, time.monotonic() + 25)
    assert api.result(entry)["interrupted"]
    assert "3" not in entry["outputs"]
    assert sum(route == api.CHAT for route, _ in operations()[length:]) == 2

    # Stub GPU telemetry to exercise failure after all successful replies.
    stop()
    installation.behavior("b2_batch")
    hold = installation.root / "hold_gpu_return"
    hold.touch()
    unverified = graph("triple", seed=30)
    length = len(operations())
    try:
        assert run_prompt(unverified, success=False)[0] is None
        assert sum(route == api.CHAT for route, _ in operations()[length:]) == 3
        assert run_prompt(unverified, success=False)[0] is None
        assert sum(route == api.CHAT for route, _ in operations()[length:]) == 3
    finally:
        hold.unlink()
        stop()
    recovered, cached = run_prompt(unverified)
    assert "2" not in cached and recovered == rows([30, 31, 32], triple)


def run_history(call, installation):
    def operations():
        return [payload for route, payload in map(json.loads, (installation.root / "operations").read_text().splitlines())
                if route == api.CHAT]

    def submit(graph, *, success=True):
        status, job = api.enqueue(call, graph)
        assert status == 200 and job, status
        result = api.result(api.history(call, job, time.monotonic() + 20))
        assert result["success"] == success, result
        return result

    graph = api.graph("test.basalt", profile="test.json", prompt="", seed=20)
    graph["2"]["inputs"]["messages"] = ["7", 0]
    graph["5"] = {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": "blue"}}
    graph["6"] = {"class_type": "BasaltMessages", "inputs": {"role": "user", "content": "pending", "images.image_1": ["5", 0]}}
    graph["7"] = {"class_type": "BasaltMessages", "inputs": {"role": "system", "content": "original", "messages": ["6", 0]}}
    graph["8"] = {"class_type": "BasaltGenerate", "inputs": graph["2"]["inputs"] | {
        "messages": ["2", 2], "system_prompt": "override", "prompt": "follow-up", "seed": 21}}
    graph["3"]["inputs"]["text"] = ["8", 0]
    graph["4"]["inputs"]["text"] = ["8", 1]
    start = len(operations())
    submit(graph)
    assert installation.metadata()["vision"] == "dynamic"
    initial, followup = operations()[start:]
    assert [turn["role"] for turn in initial["messages"]] == ["system", "user"]
    initial_png = initial["messages"][1]["content"][0]
    assert initial_png["prefix"] == "data:image/png;base64"
    turns = followup["messages"]
    assert [turn["role"] for turn in turns] == ["system", "user", "assistant", "user"]
    assert turns[0]["text_sha256"] == hashlib.sha256(b"override").hexdigest()
    assert turns[1]["content"][0] == initial_png
    assert all("reasoning_content" not in turn for turn in turns)
    graph["3"]["inputs"]["filename_prefix"] = "conversation-cache"
    assert "8" in submit(graph)["cached_nodes"]
    assert len(operations()) == start + 2

    # Attach the same earlier Generate output to both independent batch frames.
    graph["9"] = {"class_type": "B3CpuVisionFixture", "inputs": {"fixture": "pair"}}
    graph["8"] = {"class_type": "BasaltBatchGenerate", "inputs": graph["8"]["inputs"] | {
        "system_prompt": "", "images": ["9", 0], "seed": 30}}
    submit(graph)
    left, right = operations()[start + 2:]
    assert [left["seed"], right["seed"]] == [30, 31]
    assert left["messages"][:-1] == right["messages"][:-1]
    assert left["messages"][0]["text_sha256"] == hashlib.sha256(b"original").hexdigest()
    assert left["messages"][1]["content"][0] == initial_png
    assert left["messages"][-1]["content"][0] != right["messages"][-1]["content"][0]
    graph["2"]["inputs"]["prompt"] = "collision"
    submit(graph, success=False)
    assert len(operations()) == start + 4
    graph["2"]["inputs"]["prompt"] = ""
    graph["1"]["inputs"]["vision"] = "off"
    submit(graph, success=False)
    assert len(operations()) == start + 4
    print("Messages pending user, history-only Vision, branch System, cache and independent batch history passed")


def run_evidence_sample(comfy, directory, port, log, host_pid):
    from types import SimpleNamespace

    from tools.b1_acceptance.evidence import sha
    from tools.b3_acceptance import capture

    graph = json.loads((ROOT / "examples/b-3-conversation-api.json").read_text())
    graph["1"]["inputs"]["model"] = "test.basalt"
    graph_file, output = directory / "conversation-api.json", directory / "evidence.json"
    write_json(graph_file, graph)
    assert capture(SimpleNamespace(
        api_graph=graph_file, output=output, expected_sha=sha(ROOT), comfy_root=comfy,
        log=log, port=port, host_pid=host_pid, timeout=20, expect="success", chats=2,
        seeds=["0", "1"], image_counts=["0", "0"])) == 0
    report = json.loads(output.read_text())
    inputs = [row["fields"][1:3] for row in report["operations"] if row["kind"] == "chat_input"]
    assert inputs == [["0", "0"], ["1", "0"]], inputs
    assert "Name a planet" not in output.read_text()


def run_vision_fixtures(comfy, cases, directory, port, log, host_pid):
    from types import SimpleNamespace

    from tools.b1_acceptance.evidence import sha
    from tools.b3_acceptance import capture

    for case, outcome, seeds, images in (
        ("G03-auto", "success", ["31"], ["1"]),
        ("G04-limit", "execution_error", [], []),
        ("G05", "success", ["51"], ["2"]),
        ("G06", "success", ["61"], ["3"]),
        ("G07", "success", ["4294967295", "0", "1"], ["1", "1", "1"]),
        ("G08", "success", ["81", "81", "81"], ["1", "1", "1"]),
        ("G10", "success", ["101", "102"], ["1", "1"]),
    ):
        output = directory / f"{case}-evidence.json"
        status = capture(SimpleNamespace(api_graph=cases / f"{case}.json", output=output, expected_sha=sha(ROOT),
                                         comfy_root=comfy, log=log, port=port, host_pid=host_pid, timeout=25,
                                         expect=outcome, chats=len(seeds), seeds=seeds, image_counts=images))
        assert status == 0, json.loads(output.read_text())["automated"]
    print("Gentoo fixture graphs, image ordering, seeds and sanitized evidence passed on CPU")


def real_interrupt_exception(comfy):
    snippet = """
import sys
import unittest
sys.path.insert(0, sys.argv[1])
sys.argv = ["ComfyUI", "--cpu"]
from comfy import options
options.enable_args_parsing()
from comfy.model_management import InterruptProcessingException
from tests import test_external_recheck as checks

checks.InterruptProcessingException = InterruptProcessingException
suite = unittest.TestSuite([checks.ExternalRecheckTests(
    "test_r01_interrupt_keeps_exception_identity_and_aggregate_idle_is_unknown"
)])
raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
"""
    subprocess.run([sys.executable, "-B", "-c", snippet, str(ROOT)], cwd=comfy, check=True, timeout=60)


def run_supplements(comfy, directory):
    from tools.b2_acceptance.__main__ import Trial
    from tools.b2_acceptance.faults import CPU_ADAPTER, exercise_faults, fixture_config
    from tools.b2_acceptance.supplement import GROUP_A, exercise_selected, group_kv, prerequisites

    faults = {}
    outcome = exercise_faults(directory, {"comfy_python": Path(sys.executable), "comfy_root": comfy},
                              os.environ.copy(), faults, ROOT)
    assert outcome[0] == "PASS", faults
    models = directory / "models"
    models.mkdir()
    install, config = fixture_config(models, comfy, behavior="b2_ready")
    other = install.root / "b.basalt"
    other.write_bytes(b"second model fixture")
    config.update(supplement=True, second_model=other, second_profile=True,
                  second=config["baseline"] | {"profile": {"gpu": 0, "max-context": 4096, "kv": "fp16"}})
    assert not prerequisites(config, GROUP_A, None)
    work = models / "trial"
    work.mkdir()
    status = dict.fromkeys(GROUP_A, ("未実施", ""))
    observations = {}
    trial = Trial(work, config, os.environ.copy(), {}, cpu_fixture=CPU_ADAPTER)
    try:
        with patch("tools.b2_acceptance.__main__.evidence.memory", return_value={"compute_mib": []}), trial:
            exercise_selected(trial, status, observations, GROUP_A)
        assert all(outcome[0] == "PASS" for outcome in status.values()), status
        assert not trial.operations.scan(final=True)["issues"]
    except Exception:
        if trial.log.exists():
            print(trial.log.read_text()[-12000:], file=sys.stderr)
        raise
    kv_work = models / "kv-trial"
    kv_work.mkdir()
    kv_trial = Trial(kv_work, config, os.environ.copy(), {}, cpu_fixture=CPU_ADAPTER)
    try:
        with patch("tools.b2_acceptance.__main__.evidence.memory", return_value={"compute_mib": []}), kv_trial:
            assert group_kv(kv_trial, {})[0] == "PASS"
    except Exception:
        if kv_trial.log.exists():
            print(kv_trial.log.read_text()[-12000:], file=sys.stderr)
        raise
    print("Supplemental model switching, KV rejection, cache invalidation and isolated post-dispatch failures passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("comfy", type=Path)
    parser.add_argument("--chromium", type=Path, help="Also check the installed frontend using Playwright.")
    parser.add_argument("--frontend-root", type=Path, help="Use a pinned frontend static build.")
    args = parser.parse_args()
    suite = unittest.defaultTestLoader.loadTestsFromName("tests.vision_cpu")
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        sys.exit(1)
    with tempfile.TemporaryDirectory(prefix="basalt-upstream-cpu-") as temporary:
        comfy = args.comfy.resolve()
        subprocess.run([sys.executable, "-B", "-m", "tests.upstream_memory_models", str(comfy)], check=True)
        run(comfy, Path(temporary), args.chromium, args.frontend_root)
        real_interrupt_exception(comfy)
        supplements = Path(temporary) / "supplements"
        supplements.mkdir()
        run_supplements(comfy, supplements)
        from .upstream_external import run as run_external

        run_external(comfy)
