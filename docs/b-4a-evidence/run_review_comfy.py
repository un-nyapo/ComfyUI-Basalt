"""Exercise separate Auto and Keep graphs in the real ComfyUI CPU executor."""

import argparse
from pathlib import Path
import subprocess

from run_comfy import PINS, control, counters, host, node, request, scenario, source, submit


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("comfy", type=Path)
parser.add_argument("output", type=Path)
parser.add_argument("--observe-default", action="store_true")
args = parser.parse_args()
comfy = args.comfy.resolve()
directory = args.output.resolve()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=comfy, text=True).strip()
assert sha in PINS
cache_args = [] if args.observe_default else ["--cache-ram", "0", "0"]
print(f"ComfyUI {sha}, cache flags {cache_args or 'default'}", flush=True)
with host(comfy, directory, cache_args) as port:
    def resident():
        code, state = request(port, "/b4a-probe-state")
        assert code == 200
        return state["resident"]

    auto = {**source(41, "Auto"), "3": node("ReviewSink", value=["2", 0], image_seed=1)}
    keep = {**source(42, "Keep"), "3": node("ReviewSink", value=["2", 0], image_seed=1, needs_release=False)}

    scenario(port, "Auto fills cache", auto,
             {"loader": 1, "generate": 1, "policy:Auto": 1, "review:image-work": 1})
    assert resident() is False
    scenario(port, "separate Keep leaves the synthetic owner resident", keep,
             {"loader": 1, "generate": 1, "policy:Keep": 1, "review:image-work": 1})
    before = counters(port)
    submit(port, auto)
    delta = counters(port) - before
    if args.observe_default and delta:
        assert delta == {"loader": 1, "generate": 1, "policy:Auto": 1, "review:image-work": 1}
        assert resident() is False
        print("Default cache: the old Auto entry was evicted, so Auto executed again PASS")
    else:
        assert not delta and resident() is True
        print("original Auto is cached without releasing Keep PASS")
    if args.observe_default:
        raise SystemExit(0)

    auto["3"]["inputs"]["image_seed"] = 2
    before = counters(port)
    submit(port, auto, expect_error=True)
    assert counters(port) - before == {"review:blocked-image-work": 1}
    assert resident() is True
    print("image-only change reached shared-resource guard without new generation PASS")

    auto["4"] = control(["2", 0], op="Unload")
    auto["3"]["inputs"]["value"] = ["4", 0]
    scenario(port, "explicit release allows image-only change without regenerating", auto,
             {"control:Unload": 1, "review:image-work": 1})
    assert resident() is False
