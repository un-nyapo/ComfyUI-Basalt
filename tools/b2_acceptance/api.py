"""Small loopback client and workflow shared by the B-2 acceptance checks."""

import http.client
import json
import re
import time
import uuid

CHAT = "/v1/chat/completions"
_LIMIT = 4 * 1024 * 1024


def legacy_generate_outputs(schema):
    """Accept B-2 schemas and schemas with compatible trailing outputs."""
    return (bool(schema) and schema.get("output_name", [])[:2] == ["text", "reasoning"]
            and schema.get("output", [])[:2] == ["STRING", "STRING"]
            and schema.get("output_is_list", [])[:2] == [False, False])


def call(port, path, data=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        connection.request("GET" if data is None else "POST", path,
                           None if data is None else json.dumps(data).encode(),
                           {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            raw = response.read(_LIMIT + 1)
            if len(raw) > _LIMIT:
                raise ValueError("ComfyUI response exceeds the evidence client limit")
            return response.status, json.loads(raw) if raw else {}
    finally:
        connection.close()


def graph(model, *, profile=None, context=0, kv="auto", prompt="Say hello in one sentence.", seed=0,
          max_tokens=1024, sampling="model_default", output="basalt/text"):
    loader = {"model": model}
    if profile is not None:
        loader.update(profile=profile, context_length=context, kv_cache=kv)
    inputs = {"model": ["1", 0], "system_prompt": "", "prompt": prompt,
              "max_tokens": max_tokens, "sampling_mode": sampling, "seed": seed}
    if sampling == "custom":
        inputs.update({"sampling_mode." + name: value for name, value in {
            "temperature": 0.7, "top_k": 20, "top_p": 0.95, "min_p": 0.0,
            "repetition_penalty": 1.0, "presence_penalty": 0.0, "frequency_penalty": 0.0,
        }.items()})
    return {
        "1": {"class_type": "BasaltModelLoader", "inputs": loader},
        "2": {"class_type": "BasaltGenerate", "inputs": inputs},
        "3": {"class_type": "SaveText", "inputs": {"text": ["2", 0], "filename_prefix": output, "format": "txt"}},
        "4": {"class_type": "SaveText", "inputs": {"text": ["2", 1], "filename_prefix": output + "-reasoning", "format": "txt"}},
    }


def enqueue(api, workflow, *, targets=None):
    identifier = str(uuid.uuid4())
    request = {"prompt": workflow, "prompt_id": identifier}
    if targets is not None:
        request["partial_execution_targets"] = targets
    code, data = api("/prompt", request)
    if code != 200 or data.get("prompt_id") != identifier:
        return code, None
    return code, identifier


def history(api, identifier, deadline):
    identifier = str(uuid.UUID(identifier))
    while time.monotonic() < deadline:
        code, data = api("/history/" + identifier)
        if code == 200 and identifier in data:
            return data[identifier]
        time.sleep(0.15)
    raise TimeoutError("ComfyUI execution did not reach terminal history")


def result(entry, *, include_rejection=False, targets=None):
    outputs = entry.get("outputs", {})
    text_id, reasoning_id = targets if targets and len(targets) == 2 else ("3", "4")
    text = outputs.get(text_id, {}).get("text", [])
    reasoning = outputs.get(reasoning_id, {}).get("text", [])
    status = entry.get("status", {})
    cached = sorted({str(node) for event in status.get("messages", [])
                     if isinstance(event, list) and len(event) == 2 and event[0] == "execution_cached"
                     for node in event[1].get("nodes", [])
                     if str(node) in ("1", "2", "3", "4", "5", "6", "7", "8")})
    events = status.get("messages", [])
    condition = None
    for name, value in events:
        if name == "execution_error" and value.get("exception_type", "").endswith(".BasaltError"):
            message = value.get("exception_message", "")
            if re.match(r"(?:ram|vram): |unsupported: (Cannot verify Managed GPU/RAM|Managed Auto requires memory headroom|"
                        r"Managed Auto has insufficient RAM|The Basalt GPU has insufficient confirmed free VRAM)", message):
                condition = "resource_unverified_or_insufficient"
    details = {}
    if include_rejection:
        details["published_outputs"] = len(outputs)
        details["generated_node_cached"] = any(node in cached for node in ("2", "6"))
        for name, value in events:
            if name != "execution_error" or not value.get("exception_type", "").endswith(".BasaltError"):
                continue
            message = value.get("exception_message", "")
            for reason, pattern in (
                ("kv_unsupported", r"unsupported: The registered model does not advertise the selected KV format\."),
                ("registration", r"registration: Basalt rejected model registration\."),
                ("gpu_release_unverified", r"stop: (?:Generate failed and )?Managed GPU release is unverified\."),
                ("invalid_response", r"invalid_response: Invalid HTTP or JSON"),
            ):
                if re.match(pattern, message):
                    details["rejection"] = reason
                    break
    return {
        **details,
        "success": status.get("status_str") == "success",
        "interrupted": any(event[0] == "execution_interrupted" for event in status.get("messages", [])),
        "text_present": len(text) == 1 and isinstance(text[0], str) and bool(text[0].strip()),
        "reasoning_is_string": len(reasoning) == 1 and isinstance(reasoning[0], str),
        "cached_nodes": cached,
        "condition": condition,
    }
