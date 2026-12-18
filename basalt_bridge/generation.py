"""Validate Basalt chat settings and a single structured result."""

import struct

from .types import BasaltError, ErrorCode, ModelSpec

MAX_SEED = 2**32 - 1
MAX_TOKENS = 2**31 - 1
SAMPLING_DEFAULTS = {
    "temperature": 0.7, "top_k": 20, "top_p": 0.95, "min_p": 0.0,
    "repetition_penalty": 1.0, "presence_penalty": 0.0, "frequency_penalty": 0.0,
}
FLOAT_MAX = float.fromhex("0x1.fffffep+127")


def _float32(value, name):
    if type(value) not in (float, int) or not -FLOAT_MAX <= value <= FLOAT_MAX:
        raise BasaltError(ErrorCode.CONFIG, f"{name} must be a finite number representable by Basalt.")
    return struct.unpack("f", struct.pack("f", value))[0]


def chat_payload(model: ModelSpec, system_prompt, prompt, max_tokens, sampling_mode, seed):
    if not isinstance(model, ModelSpec) or not isinstance(system_prompt, str) or not isinstance(prompt, str):
        raise BasaltError(ErrorCode.CONFIG, "Generate requires a BASALT_MODEL and string prompts.")
    if len(system_prompt) + len(prompt) > 2 * 1024 * 1024:
        raise BasaltError(ErrorCode.CONFIG, "Basalt prompt exceeds the request size limit.")
    if type(max_tokens) is not int or not 0 <= max_tokens <= MAX_TOKENS:
        raise BasaltError(ErrorCode.CONFIG, "max_tokens must be a non-negative 32-bit integer.")
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise BasaltError(ErrorCode.CONFIG, "seed must be an integer from 0 to 4294967295.")
    if not isinstance(sampling_mode, dict):
        raise BasaltError(ErrorCode.CONFIG, "Select a valid Basalt sampling mode.")
    mode = sampling_mode.get("sampling_mode")
    if mode == "model_default":
        options = {}
    elif mode == "greedy":
        options = {"temperature": 0, "thinking_temperature": 0}
    elif mode == "custom":
        options = {key: sampling_mode.get(key, default) for key, default in SAMPLING_DEFAULTS.items()}
        for key in SAMPLING_DEFAULTS:
            if key != "top_k":
                _float32(options[key], key)
        top_k = options["top_k"]
        if type(top_k) is not int or not -1 <= top_k <= MAX_TOKENS:
            raise BasaltError(ErrorCode.CONFIG, "top_k must be an integer from -1 to 2147483647.")
        if (options["temperature"] < 0 or not 0 < options["top_p"] <= 1 or not 0 <= options["min_p"] <= 1
                or _float32(options["top_p"], "top_p") <= 0
                or _float32(options["repetition_penalty"], "repetition_penalty") <= 0):
            raise BasaltError(ErrorCode.CONFIG, "Use temperature >= 0, 0 < top_p <= 1, 0 <= min_p <= 1 and repetition_penalty > 0.")
    else:
        raise BasaltError(ErrorCode.CONFIG, "Select model_default, custom or greedy sampling.")
    messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
    messages.append({"role": "user", "content": prompt})
    payload = {"model": model.model_id, "messages": messages, "stream": False, "seed": seed, **options}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    return payload


def chat_result(code, data, model_id, *, vision=False):
    if code in (401, 403):
        raise BasaltError(ErrorCode.AUTH, "Basalt rejected chat authentication.")
    if vision and code == 413:
        raise BasaltError(ErrorCode.RESPONSE, "Basalt rejected the Vision request size (HTTP 413). Check the server's payload limit.")
    if vision and code == 400:
        raise BasaltError(ErrorCode.RESPONSE, "Basalt rejected the Vision request (HTTP 400). Check model image support and available context.")
    if code != 200:
        raise BasaltError(ErrorCode.RESPONSE, f"Basalt chat returned HTTP {code}. Check the server and request settings.")
    if not data or data.get("object") != "chat.completion" or "error" in data:
        raise BasaltError(ErrorCode.RESPONSE, "Basalt returned an invalid chat completion.")
    identifier = data.get("id")
    if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 512 or not identifier.isprintable()
            or data.get("model") != model_id):
        raise BasaltError(ErrorCode.RESPONSE, "Basalt chat completion has an invalid ID or unexpected model.")
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise BasaltError(ErrorCode.RESPONSE, "Basalt chat completion must have exactly one choice.")
    choice = choices[0]
    message = choice.get("message")
    finish = choice.get("finish_reason")
    if (type(choice.get("index")) is not int or choice["index"] != 0 or finish not in ("stop", "length")
            or not isinstance(message, dict) or message.get("role") != "assistant"
            or message.get("tool_calls") or message.get("function_call")):
        raise BasaltError(ErrorCode.RESPONSE, "Basalt chat did not finish with a usable assistant text reply.")
    content = message.get("content")
    reasoning = message.get("reasoning_content", "")
    if not isinstance(content, str) or not content.strip() or not isinstance(reasoning, str):
        raise BasaltError(ErrorCode.RESPONSE, "Basalt returned no valid assistant text or invalid structured reasoning.")
    try:
        content.encode("utf-8")
        reasoning.encode("utf-8")
    except UnicodeEncodeError:
        raise BasaltError(ErrorCode.RESPONSE, "Basalt returned invalid UTF-8 in assistant text or reasoning.") from None
    return content, reasoning, finish == "length"
