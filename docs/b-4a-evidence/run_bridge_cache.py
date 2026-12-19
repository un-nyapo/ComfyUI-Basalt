"""Place the B-4A passthrough after the unchanged Bridge BasaltGenerate."""

from pathlib import Path
import json
import os
import subprocess
import sys

from run_comfy import PINS, control, host, scenario, submit


root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))

from tests.support import Installation, write_json
from tests.upstream_cpu import _MEM_STUB
from tools.b2_acceptance.api import graph


def setup(directory):
    (directory / "custom_nodes/ComfyUI-Basalt").symlink_to(root, target_is_directory=True)
    (directory / "custom_nodes/basalt_memory_stub.py").write_text(_MEM_STUB)
    install = directory / "basalt"
    install.mkdir()
    installation = Installation(install)
    installation.behavior("b2_ready")
    models = directory / "models/basalt"
    models.mkdir(parents=True)
    (models / "test.basalt").symlink_to(installation.model_file)
    write_json(models / "test.json", {"version": 2, "models": [{"model": "test.basalt", "gpu": "0", "kv": "int8"}]})
    server = directory / "server.json"
    write_json(server, {"basalt_root": str(install), "basalt_python": str(installation.python)})
    return dict(os.environ, COMFYUI_BASALT_CONFIG=str(server))


def chat_count(directory):
    entries = [json.loads(line) for line in (directory / "basalt/operations").read_text().splitlines()]
    return sum(route == "/v1/chat/completions" for route, _ in entries)


def main():
    comfy = Path(sys.argv[1]).resolve()
    directory = Path(sys.argv[2]).resolve()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=comfy, text=True).strip()
    assert sha in PINS
    with host(comfy, directory, [], setup=setup) as port:
        prompt = graph("test.basalt", profile="test.json", output="before-control")
        submit(port, prompt)
        assert chat_count(directory) == 1
        prompt["3"]["inputs"].update(text=["5", 0], filename_prefix="after-control")
        prompt["5"] = control(["2", 0])
        scenario(port, "actual BasaltGenerate and new passthrough", prompt, {"control:No-op": 1})
        scenario(port, "actual BasaltGenerate and repeated passthrough", prompt, {"control:No-op": 1})
        assert chat_count(directory) == 1
        after = list((directory / "output").glob("after-control*.txt"))
        before = list((directory / "output").glob("before-control_*.txt"))
        assert len(after) == 2 and len(before) == 1
        assert all(file.read_bytes() == before[0].read_bytes() for file in after)
        print(f"Actual BasaltGenerate: one mock Chat across three prompts, identical downstream text ({sha})")


if __name__ == "__main__":
    main()
