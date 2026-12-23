"""Opt-in custom node file for the isolated 3C host only."""

import hashlib
import importlib
import json
import logging
import time

import nodes
from comfy_execution.utils import get_executing_context
from server import PromptServer


_runtime = None
_jobs = set()


def mark(event, values=None, **extra):
    # Read the immutable state already published by Runtime. No status request,
    # probe, barrier, disk read or wait on the execution path.
    at = time.monotonic_ns()
    state = _runtime._state
    context = get_executing_context()
    if values is not None:
        if type(values) is not list or any(type(v) is not str for v in values):
            raise TypeError("3C requires a standard STRING list")
        extra["digests"] = [hashlib.sha256(v.encode()).hexdigest() for v in values]
    record = dict(event=event, ns=at, prompt=context.prompt_id, node=context.node_id,
                  phase=state.phase.value, generation=state.generation, pid=state.pid, port=state.port,
                  selected=state.selected, models=[m.phase.value for m in state.models],
                  external_sleep=state.external_sleep, **extra)
    logging.info("B4R3C %s", json.dumps(record))


def install(data):
    global _runtime
    if not any(n.get("class_type") == "B4R3CReceive" for n in data.get("prompt", {}).values()):
        return data
    _jobs.add(data["prompt_id"])
    if _runtime is not None:
        return data
    control = nodes.NODE_CLASS_MAPPINGS["BasaltMemoryControl"]
    package = control.__module__.rsplit(".", 1)[0]
    _runtime = importlib.import_module(package + ".runtime").get_runtime()
    execute = control.execute.__func__
    operate = _runtime.memory_control

    @classmethod
    def observed(cls, value, operation):
        if get_executing_context().prompt_id not in _jobs:
            return execute(cls, value, operation)
        mark("enter", value, operation=operation)
        result = execute(cls, value, operation)
        mark("return", result.result[0])
        return result

    def observed_operation(target, **kwargs):
        context = get_executing_context()
        if context is None or context.prompt_id not in _jobs:
            return operate(target, **kwargs)
        mark("call", target=target.value)
        result = operate(target, **kwargs)
        mark("done")
        return result

    control.execute = observed
    _runtime.memory_control = observed_operation
    return data


class Source:
    RETURN_TYPES = ("STRING",)
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING",)}}

    def execute(self, text):
        return (text,)


class MakeList(Source):
    OUTPUT_IS_LIST = (True,)

    def execute(self, text):
        values = [f"{i}|{text}" for i in range(3)]
        mark("list", values)
        return (values,)


class Receive:
    INPUT_IS_LIST = True
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "execute"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"value": ("STRING", {"forceInput": True}), "label": ("STRING",)}}

    def execute(self, value, label):
        mark("receive", value)
        return {"ui": {"text": value, "label": label}, "result": ()}


PromptServer.instance.add_on_prompt_handler(install)
NODE_CLASS_MAPPINGS = {"B4R3CSource": Source, "B4R3CList": MakeList, "B4R3CReceive": Receive}
