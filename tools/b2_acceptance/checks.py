"""Shared workflow and operation evidence checks."""

from . import api


def managed_graph(config, *, second=False, profile=None, **overrides):
    settings = config["second" if second else "baseline"]
    values = {"profile": profile or ("second.json" if second else "baseline.json"),
              "context": settings["context"], "kv": settings["kv"], "max_tokens": config["max_tokens"]}
    return api.graph(overrides.pop("model", "second.basalt" if second else "sample.basalt"),
                     **(values | overrides))


def _successful(row):
    data = row["result"]
    return data.get("success") and data.get("text_present") and data.get("reasoning_is_string")


def _events(row, kind):
    return [event["fields"] for event in row["operations"] or () if event["kind"] == kind]


def _routes(row):
    return [fields[2] for fields in _events(row, "post")]


def _returned(row):
    records = _events(row, "returned")
    return records[-1] if records else None


def _resource_hold(*rows):
    return any(row["result"].get("condition") == "resource_unverified_or_insufficient" for row in rows)


def _returned_at(snapshot, returned):
    generation, pid, model, held = returned
    runtime = snapshot["runtime"]
    if not runtime or str(runtime[-1]["generation"]) != generation or runtime[-1]["error"]:
        return False
    last = runtime[-1]
    if model == "Stopped":
        runtime_ok = last["phase"] == "Stopped" and last["pid"] is None
    else:
        runtime_ok = (last["phase"] == "Ready" and str(last["pid"]) == pid
                      and last["models"] and f"'{model}'" in last["models"]
                      and last["external_sleep"] == held)
    if not runtime_ok:
        return False
    compute = snapshot["memory"]["compute_mib"]
    managed = {pid, *(str(row["pid"]) for row in snapshot["observed_processes"] if str(row["session"]) == pid)}
    return compute is not None and all(
        row["pid"] not in managed or row["used_gpu_memory"] == "0" for row in compute
    )
