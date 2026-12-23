"""Exercise B-4R-2 against the real ComfyUI executor and the managed Basalt double."""

import json
import time
from copy import deepcopy

from tools.b2_acceptance import api


def node(name, **inputs):
    return {"class_type": name, "inputs": inputs}


def run_memory_control(call, installation):
    installation.behavior("b2_ready")
    attempts = installation.root / "control_attempts"

    def controls():
        return attempts.read_text().splitlines() if attempts.exists() else []

    def routes():
        return [json.loads(row)[0] for row in (installation.root / "operations").read_text().splitlines()]

    def submit(graph, *, targets=None, success=True, failure=None):
        status, job = api.enqueue(call, graph, targets=targets)
        assert status == 200 and job, (status, graph)
        entry = api.history(call, job, time.monotonic() + 20)
        result = api.result(entry, targets=targets)
        assert result["success"] == success, result
        if failure is not None:
            event_name, node_id, message = failure
            assert any(name == event_name and event.get("node_id") == node_id
                       and message in event.get("exception_message", "")
                       for name, event in entry["status"]["messages"]), entry["status"]
        return entry["outputs"], result["cached_nodes"]

    schema = call("/object_info/BasaltMemoryControl")[1]["BasaltMemoryControl"]
    assert schema["is_input_list"] and schema["output_is_list"] == [True] and not schema["output_node"]
    assert schema["input"]["required"]["value"][1]["template"]["allowed_types"] == "STRING,IMAGE,BASALT_MESSAGES"

    auto = api.graph("test.basalt", profile="test.json", seed=611)
    keep = deepcopy(auto)
    keep["1"]["inputs"]["memory_policy"] = "Keep"
    before = len(routes())
    starts = len(installation.starts())
    submit(auto)
    assert routes()[before:] == ["/v1/load", api.CHAT, "/sleep"]
    before = len(routes())
    submit(keep)
    assert routes()[before:] == ["/wake", api.CHAT]
    assert len(installation.starts()) == starts + 1

    # An older Auto result can still be cached while another prompt leaves Basalt resident.
    before = len(routes())
    assert "2" in submit(auto)[1]
    assert len(routes()) == before
    memory_graph = deepcopy(auto)
    memory_graph.pop("4")
    memory_graph["5"] = node("BasaltMemoryControl", value=["2", 0], operation="Unload")
    memory_graph["3"] = node("B4CpuStringSink", value=["5", 0], label="left")
    memory_graph["6"] = node("B4CpuStringSink", value=["5", 0], label="right")
    memory_graph["7"] = node("B4CpuStringSink", value=["2", 0], label="independent")
    count = len(controls())
    submit(memory_graph, targets=["7"])
    assert len(controls()) == count and len(routes()) == before
    memory_graph["5"]["is_changed"] = "untrusted"
    output, cached = submit(memory_graph, targets=["3", "6"])
    assert "2" in cached and "5" not in cached and controls()[count:] == ["unload"]
    assert output["3"]["received"] == output["6"]["received"] == [1]
    assert routes()[before:] == ["/v1/unload"]
    # An unloaded instance is a no-op, but downstream execution must still visit Control.
    submit(memory_graph, targets=["3", "6"])
    assert controls()[count:] == ["unload", "unload"]
    assert routes()[before:] == ["/v1/unload"]

    for policy, expected in (("Sleep", ["/v1/load", api.CHAT, "/sleep"]),
                             ("Unload", ["/wake", api.CHAT, "/v1/unload"])):
        before = len(routes())
        active = deepcopy(auto)
        active["1"]["inputs"]["memory_policy"] = policy
        submit(active)
        assert routes()[before:] == expected
        assert len(installation.starts()) == starts + 1

    stand_alone = {"1": node("B4CpuControlSource", variant="text"),
                   "2": node("BasaltMemoryControl", value=["1", 0], operation="Shutdown"),
                   "3": node("B4CpuStringSink", value=["2", 0], label="fixture")}
    before = len(routes())
    count = len(controls())
    assert submit(stand_alone)[0]["3"]["received"] == [2]
    assert submit(stand_alone)[0]["3"]["received"] == [2]
    assert len(routes()) == before and controls()[count:] == ["shutdown", "shutdown"]
    assert len(installation.starts()) == starts + 1

    image_graph = {"1": node("B3CpuVisionFixture", fixture="outer"),
                   "2": node("BasaltMemoryControl", value=["1", 0], operation="Sleep"),
                   "3": node("B4CpuImageSink", value=["2", 0], label="fixture")}
    assert submit(image_graph)[0]["3"]["received"] == [2]
    message_graph = deepcopy(stand_alone)
    message_graph["2"] = node("BasaltMemoryControl", value=["1", 2], operation="Shutdown")
    message_graph["3"] = node("B4CpuMessageSink", value=["2", 0], label="fixture")
    assert submit(message_graph)[0]["3"]["received"] == [2]
    message_graph["4"] = node("BasaltMemoryControl", value=["2", 0], operation="Shutdown")
    message_graph["3"]["inputs"]["value"] = ["4", 0]
    count = len(controls())
    assert submit(message_graph)[0]["3"]["received"] == [2]
    assert controls()[count:] == ["shutdown", "shutdown"]

    count = len(controls())
    for bad_link in (None, "literal", ["1", 1], {"__value__": "wrapped"}):
        invalid = deepcopy(stand_alone)
        if bad_link is None:
            del invalid["2"]["inputs"]["value"]
        else:
            invalid["2"]["inputs"]["value"] = bad_link
        assert api.enqueue(call, invalid)[0] == 400, bad_link
    invalid = deepcopy(stand_alone)
    invalid["2"]["inputs"]["operation"] = "Wake"
    assert api.enqueue(call, invalid)[0] == 400
    for variant in ("empty", "mixed"):
        invalid = deepcopy(stand_alone)
        invalid["1"]["inputs"]["variant"] = variant
        assert not submit(invalid, success=False)[0]
    invalid = deepcopy(stand_alone)
    invalid["4"] = node("B4CpuControlSource", variant="operations")
    invalid["2"]["inputs"]["operation"] = ["4", 0]
    assert not submit(invalid, success=False)[0]
    assert len(controls()) == count

    installation.behavior("b2_batch")
    batch = api.graph("test.basalt", profile="test.json", seed=619, prompt="synthetic user")
    batch["1"]["inputs"]["memory_policy"] = "Unload"
    batch["2"]["class_type"] = "BasaltBatchGenerate"
    batch["2"]["inputs"].update(images=["5", 0], system_prompt="synthetic system")
    batch["3"] = node("B3CpuBatchSink", text=["2", 0], reasoning=["2", 1], messages=["2", 2], label="batch")
    batch.pop("4")
    batch["5"] = node("B3CpuVisionFixture", fixture="pair")
    before = len(routes())
    assert len(submit(batch)[0]["3"]["rows"]) == 2
    assert routes()[before:] == ["/v1/load", api.CHAT, api.CHAT, "/v1/unload"]
    print("Memory policies, typed Control lists, partial execution and Batch memory release passed")

    stand_alone["3"]["inputs"]["label"] = "recovery"
    submit(stand_alone)
    # Interrupt after all Chat replies, during history construction for each real node.
    # The next Runtime interrupt check must suppress the whole result under the same operation.
    one = deepcopy(keep)
    one["2"]["inputs"]["seed"] = 621
    batch["1"]["inputs"]["memory_policy"] = "Keep"
    fault_trigger = installation.root / "publication_fault"
    for graph, chats in ((one, 1), (batch, 2)):
        for fault, event, message in (
            ("interrupt", "execution_interrupted", ""), ("exception", "execution_error", "synthetic result formatting failure")
        ):
            graph["2"]["inputs"]["seed"] += 1
            fault_trigger.write_text(fault)
            starts = len(installation.starts())
            before = len(routes())
            try:
                output, cached = submit(graph, success=False, failure=(event, "2", message))
                assert not fault_trigger.exists() and not output and "2" not in cached
                # The same child sleeps after the failure. No automatic Chat replay or process replacement.
                assert routes()[before:] == ["/v1/load", *([api.CHAT] * chats), "/sleep"]
                before = len(routes())
                assert submit(graph)[0]
                assert routes()[before:] == ["/wake", *([api.CHAT] * chats)]
                assert len(installation.starts()) == starts + 1
                # A separate downstream interruption sees a cached result and leaves Keep intact.
                later = deepcopy(graph)
                later["7"] = node("B4CpuStringSink", value=["2", 0], label="interrupt")
                before = len(routes())
                output, cached = submit(later, targets=["7"], success=False,
                                        failure=("execution_interrupted", "7", ""))
                assert "2" in cached and not output and routes()[before:] == []
            finally:
                fault_trigger.unlink(missing_ok=True)
                submit(stand_alone)
    print("Keep publication interrupt and exception recovery passed for Generate and Batch Generate")

    sleep = deepcopy(stand_alone)
    sleep["2"]["inputs"]["operation"] = "Sleep"
    installation.behavior("b2_no_ram")
    keep["2"]["inputs"]["seed"] = 641
    submit(keep)
    before = len(routes())
    output, _ = submit(sleep, success=False, failure=(
        "execution_error", "2", "Basalt refused Managed Sleep due to insufficient RAM. Separate GPU recovery succeeded."
    ))
    assert routes()[before:] == ["/sleep", "/v1/unload"] and not output
    assert submit(sleep)[0]["3"]["received"] == [2]  # Now an unloaded no-op.
    assert routes()[before:] == ["/sleep", "/v1/unload"]
    installation.behavior("b2_ready")
    keep["2"]["inputs"]["seed"] = 642
    before = len(routes())
    assert submit(keep)[0]
    assert routes()[before:] == ["/v1/load", api.CHAT]

    submit(stand_alone)
    keep["2"]["inputs"]["seed"] = 643
    submit(keep)
    before = len(routes())
    assert "2" in submit(keep)[1] and routes()[before:] == []
    hold = installation.root / "hold_gpu_return"
    hold.touch()
    try:
        output, _ = submit(sleep, success=False, failure=(
            "execution_error", "2", "Managed sleep failed; GPU recovery is unverified."
        ))
        assert not output and routes()[before:] == ["/sleep", "/v1/unload"]
        before = len(routes())
        output, cached = submit(keep, success=False, failure=(
            "execution_error", "2", "Previous Managed GPU release is unverified."
        ))
        assert not output and "2" not in cached and routes()[before:] == []
    finally:
        hold.unlink()
        submit(stand_alone)
    output, cached = submit(keep)
    assert output and "2" in cached and routes()[before:] == []
    keep["2"]["inputs"]["seed"] = 644
    assert submit(keep)[0]
    assert routes()[before:] == ["/v1/load", api.CHAT]
    submit(stand_alone)
    print("Memory Control failed Sleep, separate recovery, downstream suppression and GPU fault cache restriction passed")
