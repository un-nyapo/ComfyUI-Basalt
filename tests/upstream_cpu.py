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

_MEM_STUB = '''
import importlib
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
        return {"required": {"fixture": (["pair", "blue", "outer"],)}}

    def execute(self, fixture):
        import torch

        pair = torch.tensor([[1., 0., 0.], [0., 1., 0.]])[:, None, None, :].expand(-1, 2, 3, -1)
        blue = torch.tensor([0., 0., 1.]).expand(1, 4, 1, 3)
        return ({"pair": [pair], "blue": [blue], "outer": [pair, blue]}[fixture],)

class Memory:
    wake_mib = None

    def used(self, pid):
        return 1024

    def prepare(self, *, waking):
        pass

    def can_sleep(self, pid):
        return True

    def released(self, pid, deadline):
        return True

def install_adapter(data):
    generator = nodes.NODE_CLASS_MAPPINGS["BasaltGenerate"]
    package = generator.__module__.rsplit(".", 1)[0]
    runtime = importlib.import_module(package + ".runtime").get_runtime()
    runtime._memory_factory = lambda *args: Memory()
    return data

PromptServer.instance.add_on_prompt_handler(install_adapter)
NODE_CLASS_MAPPINGS = {"B2CpuNoiseSink": NoiseSink, "B3CpuVisionFixture": VisionFixture}
'''


def run(comfy, directory, chromium=None):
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
        child = subprocess.Popen([sys.executable, "-B", "main.py", "--cpu", "--disable-auto-launch",
                                  "--base-directory", str(directory), "--port", str(port)],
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
        assert generate["output_name"] == ["text", "reasoning"]
        assert generate["output_is_list"] == [False, False]
        vision_schema = loader["input"]["optional"]["vision"][1]
        assert vision_schema["options"] == ["auto", "off", "dynamic"] and vision_schema["default"] == "auto"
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
        for node, field, value in (("1", "memory_policy", "keep"), ("2", "n", 2)):
            unsupported = api.graph("test.basalt", profile="test.json")
            unsupported[node]["inputs"][field] = value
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
        subprocess.run([sys.executable, "-B", "-m", "basalt_bridge.testing", "send", "stop"], cwd=ROOT, env=env,
                       check=True, stdout=subprocess.DEVNULL, timeout=15)
        assert "2" in submit(workflow)["cached_nodes"]
        assert chat_count() == 6 and len(installation.starts()) == 1
        replacement = install_dir / "replacement.basalt"
        replacement.write_bytes(b"new test model")
        replacement.replace(installation.model_file)
        assert "2" not in submit(workflow)["cached_nodes"]
        assert chat_count() == 7 and len(installation.starts()) == 2
        run_vision(call, submit, install_dir)
        count = chat_count()
        model.unlink()
        assert api.enqueue(call, workflow)[0] == 400
        assert chat_count() == count
        print("V3 schemas, legacy API, validation, standard cache and Vision Autogrow/LIST passed")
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
    args = parser.parse_args()
    suite = unittest.defaultTestLoader.loadTestsFromName("tests.vision_cpu")
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        sys.exit(1)
    with tempfile.TemporaryDirectory(prefix="basalt-upstream-cpu-") as temporary:
        comfy = args.comfy.resolve()
        run(comfy, Path(temporary), args.chromium)
        real_interrupt_exception(comfy)
        supplements = Path(temporary) / "supplements"
        supplements.mkdir()
        run_supplements(comfy, supplements)
