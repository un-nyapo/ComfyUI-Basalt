"""Submit one manually gated Memory Control graph to the isolated 3C host."""

import hashlib
import json
from pathlib import Path
import re

from . import b4r3a as auto, b4r3b as policy
from .b1_acceptance import linux, trial
from .b2_acceptance import api
from .b2_acceptance.checks import _events, _routes
from .b4r3b import require


CASES = {
    # operation, graph seed, expected POSTs, terminal model or runtime phase
    "G08a": ("Sleep", None, [], "Stopped"),
    "G08b": ("Unload", None, [], "Stopped"),
    "G08c": ("Shutdown", None, [], "Stopped"),
    "G09": ("Sleep", 31, ["/v1/load", api.CHAT, "/sleep"], "Asleep"),
    "G10": ("Sleep", 31, [], "Asleep"),
    "G11": ("Unload", 32, ["/wake", api.CHAT, "/v1/unload"], "Unloaded"),
    "G12": ("Sleep", 33, ["/v1/load", api.CHAT, "/sleep"], "Asleep"),
    "G13": ("Shutdown", 34, ["/wake", api.CHAT], "Stopped"),
}
SNAPS = ("before.json", "tracked.json", "after.json")
FILES = (*SNAPS, "api.json", "summary.json", "samples.jsonl")


def graph(case, model, profile):
    operation, seed, _, _ = CASES[case]
    if seed is None:
        nodes = {"2": dict(class_type="B4R3CSource", inputs=dict(text="trial-" + case))}
    else:
        nodes = auto.graph(case, model, profile, "unused", seed=seed)
        del nodes["3"], nodes["4"]
        nodes["1"]["inputs"]["memory_policy"] = "Keep"
    source = ["2", 0]
    if case == "G12":
        nodes["3"] = dict(class_type="B4R3CList", inputs=dict(text=source))
        source = ["3", 0]
    nodes["5"] = dict(class_type="BasaltMemoryControl", inputs=dict(value=source, operation=operation))
    nodes["6"] = dict(class_type="B4R3CReceive", inputs=dict(value=["5", 0], label=case))
    return nodes


def trace(path, start, end):
    records = []
    with path.open("rb") as log:
        log.seek(start)
        while log.tell() < end:
            offset = log.tell()
            line = log.readline()
            if b"B4R3C " in line:
                record = json.loads(line.split(b"B4R3C ", 1)[1])
                records.append(dict(record, offset=offset))
    return records


def check_execution(case, job, entry, records, prior):
    operation, seed, _, _ = CASES[case]
    result = api.result(entry)
    cached = result["cached_nodes"]
    require(result["success"] and not result["interrupted"] and set(entry["outputs"]) == {"6"}
            and sum(name == "execution_cached" for name, _ in entry["status"]["messages"]) == 1,
            "missing success, cache report or sole downstream output")
    require((cached == ["1", "2"] if case == "G10" else
             not cached or (seed is not None and case != "G09" and cached == ["1"])), "unexpected cache")
    output = entry["outputs"]["6"]
    values = output["text"]
    require(output["label"] == [case] and type(values) is list and len(values) == (3 if case == "G12" else 1)
            and all(type(v) is str and v.strip() for v in values), "missing downstream STRING output")
    if seed is None:
        require(values == ["trial-" + case], "standalone STRING changed")
    if case == "G12":
        text = values[0][2:]
        require(text.strip() and values == [f"{i}|{text}" for i in range(3)], "wrong list contents or order")
    digests = [hashlib.sha256(v.encode()).hexdigest() for v in values]
    if case == "G10":
        require(digests == prior["result"]["digests"], "different G09 output")
    expected = ([("list", "3")] if case == "G12" else []) + [
        ("enter", "5"), ("call", "5"), ("done", "5"), ("return", "5"), ("receive", "6")]
    require([(r["event"], r["node"]) for r in records] == expected
            and all(r["prompt"] == job for r in records)
            and all(a["ns"] < b["ns"] and a["offset"] < b["offset"] for a, b in zip(records, records[1:])),
            "missing, repeated, foreign or unordered Control / receiver")
    require(records[-5]["operation"] == [operation] and records[-4]["target"] == operation.lower()
            and all(r["digests"] == digests for r in records if r["event"] not in ("call", "done")),
            "operation or values changed")
    return dict(cached_nodes=cached, digests=digests, success=True)


def check_state(record, state):
    expected = {key: state.get(key) for key in ("phase", "pid", "port", "selected", "external_sleep", "generation")}
    expected["models"] = [m["phase"] for m in state["models"]]
    require(all(record[key] == value for key, value in expected.items()), "wrong state at " + record["event"])
