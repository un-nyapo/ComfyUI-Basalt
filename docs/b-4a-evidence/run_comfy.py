"""Run B-4A's isolated CPU fixture with the pinned ComfyUI and Frontend."""

import argparse
from collections import Counter
from contextlib import contextmanager
import importlib.metadata
import json
from pathlib import Path
import signal
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


PINS = {
    "7f20a415bf002e077efb04698fe8e49bf610a01c": "1.61.13",
    "48fda4d98b8af6057f294cc2e41f2d1750149455": "1.61.21",
}
HERE = Path(__file__).resolve().parent
KINDS = ["STRING", "IMAGE", "BASALT_MESSAGES"]


def request(port, path, data=None):
    payload = None if data is None else json.dumps(data).encode()
    req = Request(f"http://127.0.0.1:{port}{path}", payload, {"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def wait_for(call, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = call()
        if value is not None:
            return value
        time.sleep(0.1)
    raise TimeoutError("ComfyUI did not report the expected result")


@contextmanager
def host(comfy, directory, extra, setup=None):
    directory.mkdir()
    custom = directory / "custom_nodes"
    custom.mkdir()
    shutil.copyfile(HERE / "comfy_fixture.py", custom / "b4a_cpu_fixture.py")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = [sys.executable, "-B", "main.py", "--cpu", "--disable-auto-launch",
               "--listen", "127.0.0.1", "--port", str(port), "--base-directory", str(directory), *extra]
    env = setup(directory) if setup else None
    with (directory / "comfy.log").open("wb") as log:
        process = subprocess.Popen(command, cwd=comfy, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            def ready():
                if process.poll() is not None:
                    raise RuntimeError(f"See {log.name}")
                try:
                    status, info = request(port, "/object_info/B4AProbeControl")
                except (URLError, TimeoutError):
                    return None
                return info if status == 200 and "B4AProbeControl" in info else None

            schema = wait_for(ready, 90)["B4AProbeControl"]
            assert schema["output"] == ["COMFY_MATCHTYPE_V3"]
            assert schema["output_is_list"] == [True] and schema["is_input_list"] is True
            assert schema["input"]["required"]["value"][1]["template"]["allowed_types"] == ",".join(KINDS)
            yield port
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=10)


def node(kind, **inputs):
    return {"class_type": "B4AProbe" + kind, "inputs": inputs}


def control(source, *, op="No-op", fingerprint="always", terminal=False):
    return node("TerminalControl" if terminal else "Control", value=source, operation=op, fingerprint=fingerprint)


def source(seed=0, policy=None):
    loader = node("Loader") if policy is None else node("Loader", policy=policy)
    return {"1": loader, "2": node("Generate", policy=["1", 0], seed=seed)}


def submit(port, graph, targets=None, expect_error=False):
    packet = {"prompt": graph}
    if targets is not None:
        packet["partial_execution_targets"] = targets
    code, body = request(port, "/prompt", packet)
    assert code == 200, (code, body)
    prompt_id = body["prompt_id"]

    def history():
        entry = request(port, "/history/" + prompt_id)[1].get(prompt_id)
        return entry if entry and entry.get("status") else None

    outcome = wait_for(history, 20)["status"]
    assert outcome["status_str"] == ("error" if expect_error else "success"), outcome


def counters(port):
    return Counter(request(port, "/b4a-probe-counts")[1])


def scenario(port, name, graph, changes, targets=None):
    before = counters(port)
    submit(port, graph, targets)
    delta = counters(port) - before
    assert delta == Counter(changes), (name, delta, changes)
    print(f"{name} PASS {json.dumps(dict(delta), sort_keys=True)}", flush=True)


def backend(port):
    g = source()
    g["3"] = control(["2", 0])
    g["4"] = node("SinkSTRING", value=["3", 0], label="left")
    g["5"] = node("SinkSTRING", value=["3", 0], label="right")
    g["6"] = node("Independent", seed=0)
    scenario(port, "fan-out first", g,
             {"loader": 1, "generate": 1, "policy:Auto": 1, "control:No-op": 1,
              "sink:left": 1, "sink:right": 1, "independent": 1})
    scenario(port, "always / No-op replay", g, {"control:No-op": 1, "sink:left": 1, "sink:right": 1})
    scenario(port, "partial / reachable", g, {"control:No-op": 1, "sink:right": 1}, ["5"])
    scenario(port, "partial / unreachable", g, {}, ["6"])
    g["7"] = control(["3", 0], op="Sleep")
    g["8"] = node("SinkSTRING", value=["7", 0], label="chain")
    scenario(port, "two controls in series", g, {"control:No-op": 1, "control:Sleep": 1, "sink:chain": 1}, ["8"])

    g = source(1)
    for i in range(2):
        g[str(3 + i)] = control(["2", 0], op="Unload", terminal=True, fingerprint="stable")
    scenario(port, "two terminal IDs / same inputs", g,
             {"generate": 1, "policy:Auto": 1, "control:Unload": 2})
    scenario(port, "Output Node and NOT_IDEMPOTENT cache same IDs", g, {})
    g["3"]["inputs"]["fingerprint"] = "always"
    scenario(port, "unconsumed terminal control selected", g, {"control:Unload": 1}, ["3"])

    g = source(2)
    g["3"] = node("SinkSTRING", value=["2", 0], label="plain")
    g["4"] = control(["2", 0], op="Sleep")
    scenario(port, "unconsumed non-output control", g, {"generate": 1, "policy:Auto": 1, "sink:plain": 1})
    scenario(port, "ordinary Auto unchanged", g, {})
    g["1"]["inputs"]["policy"] = "Keep"
    scenario(port, "policy change with same effective fingerprint", g,
             {"loader": 1, "generate": 1, "policy:Keep": 1, "sink:plain": 1})
    scenario(port, "Keep cached / no release side effect", g, {})
    g["4"]["inputs"]["operation"] = "Shutdown"
    g["3"]["inputs"]["value"] = ["4", 0]
    scenario(port, "explicit release after cached Keep", g, {"control:Shutdown": 1, "sink:plain": 1})

    g = source(3)
    for index, kind in enumerate(KINDS):
        g[str(3 + 2 * index)] = control(["2", index])
        g[str(4 + 2 * index)] = node("Sink" + kind, value=[str(3 + 2 * index), 0], label=kind)
    scenario(port, "API STRING, IMAGE, BASALT_MESSAGES and native lists", g, {
        "generate": 1, "policy:Auto": 1, "loader": 1, "control:No-op": 3, **{"sink:" + kind: 1 for kind in KINDS},
    })
    bad = {**g, "4": node("SinkSTRING", value=["5", 0], label="invalid")}
    before = counters(port)
    submit(port, bad, ["4"], expect_error=True)
    assert counters(port) - before == Counter({"control:No-op": 1, "sink:invalid": 1})
    print("API mismatch accepted by prompt validation, discovered by typed sink PASS", flush=True)

    g = {"1": node("Empty"), "2": control(["1", 0]), "3": node("EmptySink", value=["2", 0], label="empty")}
    scenario(port, "empty native list", g, {"control:No-op": 1, "empty": 1})


def forced_output(port):
    g = {**source(), "3": control(["2", 0], terminal=True, fingerprint="stable", op="Sleep")}
    scenario(port, "forced output first", g, {"loader": 1, "generate": 1, "policy:Auto": 1, "control:Sleep": 1})
    scenario(port, "force-output-rerun only reruns terminal", g, {"control:Sleep": 1})


def browser(port, chromium, directory):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=chromium,
                                         args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
        page.wait_for_function(
            "'B4AProbeControl' in (window.LiteGraph?.registered_node_types ?? {}) && window.comfyAPI?.app?.app?.graph",
            timeout=45000,
        )
        data = page.evaluate("""async kinds => {
            const { app } = await import('/scripts/app.js')
            const tick = () => new Promise(resolve => requestAnimationFrame(resolve))
            const check = (value, message) => { if (!value) throw Error(message) }
            app.graph.clear()
            const add = (type, x, y) => {
                const node = window.LiteGraph.createNode('B4AProbe' + type)
                app.graph.add(node)
                node.pos = [x, y]
                return node
            }
            const loader = add('Loader', 0, 0)
            const source = add('Generate', 240, 0)
            loader.connect(0, source, source.findInputSlot('policy'))
            const ids = []
            for (const [i, kind] of kinds.entries()) {
                const relay = add('Control', 480, 180 * i)
                const sink = add('Sink' + kind, 750, 180 * i)
                sink.widgets.find(w => w.name === 'label').value = 'GUI-' + kind
                source.connect(i, relay, relay.findInputSlot('value'))
                await tick()
                const value = relay.inputs[relay.findInputSlot('value')]
                check(value.link != null, 'Input link ' + kind)
                check(value.type === kinds.join(',') && relay.outputs[0].type === kind,
                      'MatchType input union and concrete output ' + kind)
                relay.connect(0, sink, sink.findInputSlot('value'))
                check(sink.inputs[sink.findInputSlot('value')].link != null, 'Output link ' + kind)
                ids.push([relay.id, sink.id])
            }
            const imageRelay = app.graph.getNodeById(ids[1][0])
            const wrong = add('SinkSTRING', 750, 560)
            imageRelay.connect(0, wrong, wrong.findInputSlot('value'))
            check(wrong.inputs[wrong.findInputSlot('value')].link == null, 'Wrong GUI type must not connect')
            app.graph.remove(wrong)
            const workflow = JSON.parse(JSON.stringify(app.graph.serialize()))
            await app.loadGraphData(workflow)
            await tick()
            const prompt = (await app.graphToPrompt()).output
            for (const [i, kind] of kinds.entries()) {
                const [relayId, sinkId] = ids[i]
                const relay = app.graph.getNodeById(relayId)
                check(relay.outputs[0].type === kind, 'Restored type ' + kind)
                check(JSON.stringify(prompt[relayId].inputs.value) === JSON.stringify([String(source.id), i]),
                      'Restored input ' + kind)
                check(JSON.stringify(prompt[sinkId].inputs.value) === JSON.stringify([String(relayId), 0]),
                      'Restored output ' + kind)
            }
            return { workflow, prompt }
        }""", KINDS)
        browser.close()
    for name, payload in data.items():
        (directory / f"{name}.json").write_text(json.dumps(payload, indent=2) + "\n")
    before = counters(port)
    submit(port, data["prompt"])
    delta = counters(port) - before
    assert delta["control:No-op"] == 3 and all(delta["sink:GUI-" + k] == 1 for k in KINDS), delta
    print("GUI concrete types, rejection, serialization, reload and exported API execution PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("comfy", type=Path)
    parser.add_argument("output", type=Path, help="New directory for logs and workflow evidence")
    parser.add_argument("--chromium", required=True, type=Path)
    args = parser.parse_args()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=args.comfy, text=True).strip()
    frontend = importlib.metadata.version("comfyui-frontend-package")
    assert PINS.get(sha) == frontend, (sha, frontend)
    print(f"ComfyUI {sha} Frontend {frontend} Python {sys.version.split()[0]} "
          f"Torch {importlib.metadata.version('torch')} "
          + subprocess.check_output([args.chromium, "--version"], text=True).strip(), flush=True)
    output = args.output.resolve()
    output.mkdir()
    with host(args.comfy, output / "default", []) as port:
        backend(port)
        browser(port, args.chromium, output)
    with host(args.comfy, output / "forced", ["--force-output-rerun"]) as port:
        forced_output(port)


if __name__ == "__main__":
    main()
