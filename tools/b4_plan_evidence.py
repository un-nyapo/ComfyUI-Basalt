"""Allowlisted evidence from the fixed native planner's JSON."""

import re

from basalt_bridge.integration.models import KV_FORMATS
from basalt_bridge.integration.planning import decode_result

_CAPACITY_MESSAGES = (
    r"(?:qwen35|deepseek41|ernie55|hy4flash|inkling2): out of device memory for \d+ MiB of weights(?:, \d+ MiB (?:are )?free)?",
    r"qwen35: 1 session\(s\) of \d+ cells need \d+ MiB, \d+ MiB are free; lower --max-context or --max-running",
    r"--max-context \d+: its KV leaves the main card's expert cache \d+ slots, a token needs \d+",
    r"the main card has \d+ MiB free; the dense weights, the session and the reserve take \d+ MiB, which leaves no expert cache",
    r"the experts need \d+ GiB of RAM, \d+ GiB is available",
    r"--max-context \d+ is outside 1,024 \.\. \d+",
)
_NULL_MESSAGES = (
    r"[a-z0-9_]{1,24}: this model's start sizes its memory as it allocates, with no dry run",
    r"qwen4exp: the dry run covers the models with routed experts",
)


def _reason(value, patterns):
    if value is None or value == "":
        return value
    if isinstance(value, str) and len(value) <= 512 and any(re.fullmatch(pattern, value, re.ASCII) for pattern in patterns):
        return value
    return "[redacted]"


def _numbers(obj, fields):
    if not isinstance(obj, dict):
        return {}
    return {key: obj[key] for key in fields.split()
            if type(obj.get(key)) is int and 0 <= obj[key] < 2**64}


def _choice(value, choices):
    return value if value in choices else None


def _gpu_rows(rows, extract):
    if not isinstance(rows, list) or len(rows) > 16:
        return []
    return [extract(row) for row in rows if isinstance(row, dict)]


def _card(row):
    experts = row.get("experts")
    result = _numbers(row, "device visible free total used reserve reclaimed weights workspace runtime vision")
    result["role"] = _choice(row.get("role"), ("main", "peer", "split"))
    result["kv"] = _numbers(row.get("kv"), "bytes per_token full")
    result["experts"] = _numbers(experts, "count full bytes")
    share = experts.get("share") if isinstance(experts, dict) else None
    if type(share) in (int, float) and 0 <= share <= 1:
        result["experts"]["share"] = share
    return result


def details(raw, returncode, uuid):
    """Keep numeric evidence even when the capacity decision is negative."""
    evidence = {"exit_code": returncode}
    try:
        native = decode_result(raw)
    except (ValueError, IndexError, RecursionError):
        return evidence | {"decoded": False}
    if not isinstance(native, dict):
        return evidence | {"decoded": False}
    # Log only the already disclosed target UUID, even when the response does not match it.
    reason = native.get("memory_reason")
    safe_reason = ("CUDA free memory could not be read"
                   if isinstance(reason, str) and reason.endswith(": its free memory cannot be read")
                   else _reason(reason, _NULL_MESSAGES))
    evidence.update(decoded=True, device_matches=native.get("devices") == uuid,
                    devices=_gpu_rows(native.get("cards"), lambda row: _numbers(row, "visible smi") | {
                        "uuid": uuid if row.get("token") == uuid else None}),
                    memory_reason=safe_reason)
    memory = native.get("memory")
    if not isinstance(memory, dict):
        return evidence | {"memory": None}
    host = memory.get("host")
    return evidence | {"memory": {
        "verdict": _choice(memory.get("verdict"), ("fits", "ram", "no")),
        "why": _reason(memory.get("why"), _CAPACITY_MESSAGES),
        "kv": _choice(memory.get("kv"), KV_FORMATS),
        **_numbers(memory, "context"),
        "experts": _numbers(memory.get("experts"), "total bytes"),
        "cards": _gpu_rows(memory.get("cards"), _card),
        "host": _numbers(host, "experts expert_bytes ple pinned total available") | {
            "ple_mode": _choice(host.get("ple_mode"), ("ram", "gpu", "mmap", "file"))
            if isinstance(host, dict) else None},
    }}
