"""Run one manually gated B-4R-3B Managed text case on the 3A trial host setup."""

import json

from . import b4r3a as auto
from .b1_acceptance import linux, trial
from .b2_acceptance import api
from .b2_acceptance.checks import _events, _routes

CASES = {
    "G03": (None, "Keep", 21, ["/v1/load", api.CHAT]),
    "G04": ("G03", "Keep", 22, [api.CHAT]),
    "G05": ("G04", "Sleep", 22, [api.CHAT, "/sleep"]),
    "G06": ("G05", "Unload", 23, ["/wake", api.CHAT, "/v1/unload"]),
    "G07": ("G06", "Auto", 24, ["/v1/load", api.CHAT]),
}


def graph(case, model, profile, prefix):
    _, policy, seed, _ = CASES[case]
    nodes = auto.graph(case, model, profile, prefix, seed=seed)
    nodes["1"]["inputs"]["memory_policy"] = policy
    return nodes


def timings(samples, events):
    """Use the first sample past each log line, not the duration of an HTTP request."""
    span = samples[-1]["elapsed_s"] - samples[0]["elapsed_s"]
    result = dict(observation_s=round(span, 3), mean_interval_s=round(span / (len(samples) - 1), 3),
                  control_estimates_s={})
    pending = None
    for event in events:
        kind, fields = event["kind"], event["fields"]
        if kind == "chat_finish":
            result["chat_s"] = float(fields[2])
        if kind not in ("post", "control"):
            continue
        at = next((s["elapsed_s"] for s in samples if s.get("offset", -1) > event["offset"]), None)
        if kind == "post":
            pending = fields[2], at
        elif pending and fields[0] == pending[0] and None not in (at, pending[1]) and at > pending[1]:
            result["control_estimates_s"][fields[0]] = round(at - pending[1], 3)
    return result


def require(condition, reason):
    if not condition:
        raise SystemExit("HOLD: " + reason)


def checkpoint(state, snap, gpu):
    """Separate the Managed session from ComfyUI and unrelated extensions."""
    memory = snap["memory"]
    require(memory["ram_kib"].get("MemAvailable") is not None and memory["vram_mib"]
            and all(r["memory.used"].isdigit() for r in memory["vram_mib"])
            and snap["compute_observation_available"], "missing RAM/VRAM or compute snapshot")
    # A previously tracked PID can still have a Compute row after disappearing
    # from /proc. Do not attribute it to a new generation or silently drop it.
    current = {r["pid"] for r in snap["processes"] if r["identity_still_current"]}
    require(all(int(r["pid"]) in current for r in snap["compute_by_session"]),
            "unresolved GPU process after session change")
    if state["phase"] == "Stopped":
        require(not state.get("pid") and not state["models"], "inconsistent Stopped state")
        return None
    require(state["phase"] == "Ready" and state.get("pid") and state.get("port")
            and state["selected"] and len(state["models"]) == 1 and type(state["external_sleep"]) is bool,
            "unverified Managed state")
    pid = state["pid"]
    family = {r["pid"]: r for r in snap["processes"] if r["session"] == pid}
    require(pid in family and all(r["identity_still_current"] for r in family.values())
            and any(r["port"] == state["port"] and r["owners"] == [pid] for r in snap["listeners"]),
            "missing Managed session or listener")
    rows = [r for r in snap["compute_by_session"] if int(r["pid"]) in family]
    require(all(r["gpu_uuid"].lower() == gpu and r["used_gpu_memory"].isdigit() for r in rows),
            "unverified Managed GPU usage")
    used = sum(int(r["used_gpu_memory"]) for r in rows)
    phase = state["models"][0]["phase"]
    require((phase == "Awake" and not state["external_sleep"] and used > 0)
            or (phase == "Asleep" and state["external_sleep"] and not used)
            or (phase == "Unloaded" and not used), "GPU residency and model state disagree")
    return dict(pid=pid, start_ticks=family[pid]["start_ticks"], owned_mib=used)


def prior_case(output, report, log, env):
    previous = report["confirmed"]
    before, start = report["before"], report["start"]
    if not previous:
        require(before == env["initial"] and before["phase"] == "Stopped" and not before["generation"]
                and not log.records, "G03 needs a fresh Managed host")
        return []
    prior = output.parent / previous
    for name in ("before.json", "tracked.json", "after.json", "samples.jsonl", "api.json", "summary.json"):
        path = prior / name
        require(path.is_file() and path.stat().st_size, "incomplete prior evidence")
    last = json.loads((prior / "summary.json").read_text())
    require(last["case"] == previous and last["reviewable"] and last["identity"] == report["identity"]
            and last["after"] == before and last["end"]["post_sequence"] == start["post_sequence"]
            and last["end"]["offset"] <= start["offset"] and last["gpu"] == report["gpu"],
            "prior result, host, model, generation or POST continuity changed")
    report["previous_owner"] = last["owner_after"]
    return [prior / "tracked.json", prior / "after.json"]


def check_operations(report, data, snap, env):
    before, after = report["before"], report["after"]
    case, policy, gpu = report["case"], report["policy"], report["gpu"]
    expected = CASES[case][3]
    events = {"operations": report["events"]}
    result = report["result"]
    require(result["success"] and result["text_present"] and result["reasoning_is_string"]
            and not result["generated_node_cached"] and result["published_outputs"] == 2
            and (case == "G04" or "1" not in result["cached_nodes"]), "output or cache mismatch")
    routes = _routes(data)
    require(routes == _routes(events) and routes[:len(expected)] == expected
            and all(mode == "managed" for _, mode, _ in _events(data, "post"))
            and report["end"]["post_sequence"] == report["start"]["post_sequence"] + len(routes),
            "unexpected POST order or count")
    finishes = _events(data, "chat_finish")
    require(len(finishes) == 1 and finishes[0][:2] == ["managed", "200"], "missing successful Chat")
    controls = _events(data, "control")
    if policy == "Auto":
        require(auto.review(before, after, data, snap, result), "unverified Auto return")
    else:
        require(routes == expected and controls == [[route, "200"] for route in routes if route != api.CHAT]
                and not _events(events, "reconcile"), "explicit operation failed or needs reconciliation")

    restart = case == "G07" and before["external_sleep"]
    new = case == "G03" or restart
    generation = before["generation"] + int(new)
    require(after["generation"] == generation, "unexpected generation change")
    configs = _events(events, "config")
    require(len(configs) == int(new) and _events(events, "vision") == ([[str(generation), "off"]] if new else []),
            "unexpected startup or Vision setting")
    if new:
        gen, dev, inode, index, context, kv = configs[0]
        require((int(gen), int(dev), int(inode), index, context, kv) ==
                (generation, env["model_dev"], env["model_inode"], env["gpu"][0]["index"], "8192", "int8"),
                "wrong model or effective settings")
    elif after["phase"] != "Stopped":
        require(after["pid"] == before["pid"] and after["port"] == before["port"]
                and after["selected"] == before["selected"]
                and report["owner_after"]["start_ticks"] == report["owner_before"]["start_ticks"],
                "Managed owner changed")

    returned = _events(data, "returned")
    releases = [f for f in _events(data, "memory") if f[0] == "release"]
    require(len(releases) == len(returned) == int(restart) + int(policy != "Keep")
            and all(f[1] == gpu and f[2].startswith("owned_vram_mib=0 ") for f in releases),
            "missing or unexpected GPU return")
    if after["phase"] == "Stopped":
        stopped = int(returned[-1][1])
        require(not any(stopped in r["owners"] for r in snap["listeners"]), "stopped listener remains")
    if restart:
        old = before["pid"]
        kinds = [e["kind"] for e in data["operations"]]
        require(returned[0] == [str(before["generation"]), str(old), "Stopped", "False"]
                and kinds.index("memory") < kinds.index("returned") < kinds.index("config") < kinds.index("post")
                and not any(r["session"] == old for r in snap["processes"])
                and not any(old in r["owners"] for r in snap["listeners"]), "old hold not cleared before Load")
    if policy != "Auto":
        milestones = [e["kind"] for e in data["operations"]
                      if e["kind"] in ("post", "control", "chat_finish", "returned")
                      or (e["kind"] == "memory" and e["fields"][0] == "release")]
        ordered = [kind for route in expected for kind in ("post", "chat_finish" if route == api.CHAT else "control")]
        require(milestones == ordered + ([] if policy == "Keep" else ["memory", "returned"]),
                "out-of-order control or release")
        phase = {"Keep": "Awake", "Sleep": "Asleep", "Unload": "Unloaded"}[policy]
        require(after["phase"] == "Ready" and after["models"][0]["phase"] == phase, "wrong terminal state")
        if policy != "Keep":
            require(returned == [[str(generation), str(after["pid"]), phase, str(after["external_sleep"])]],
                    "explicit return mismatch")


def run(args):
    previous, policy, seed, _ = CASES[args.case]
    require(args.confirm == previous, f"check the preceding case before {args.case}")
    root = args.run.resolve(strict=True)
    output = root / "evidence" / args.case
    output.mkdir()  # Never submit twice or overwrite diagnostic files.
    report = dict(case=args.case, policy=policy, seed=seed, confirmed=previous, reviewable=False)
    try:
        host, log, plugin, env = auto.begin(args, report)
        require(env["gpu"] and len(env["gpu"]) == 1, "verify the single trial GPU")
        gpu = report["gpu"] = env["gpu"][0]["uuid"].lower()
        paths = prior_case(output, report, log, env)
        before = auto.snapshot(args, output / "before.json", paths)
        owner = report["owner_before"] = checkpoint(report["before"], before, gpu)
        if previous:
            require(owner and owner["start_ticks"] == report["previous_owner"]["start_ticks"], "Managed PID reused")
        nodes = graph(args.case, args.model, args.profile, root.name)
        args.api_graph = trial.private_json(root / f"{args.case}.json", nodes)
        args.output = output / "api.json"
        args.chats, args.seeds, args.image_counts, args.expect = 1, [str(seed)], ["0"], "success"

        def measured(row):
            return (row.get("available_kib") is not None and gpu in row.get("free_mib", {})
                    and row.get("compute") is not None
                    and all(r["used_gpu_memory"].isdigit() for r in row["compute"]))

        try:
            code = auto.observe(args, host, log, output, report, validate_sample=measured)
        finally:
            report["end"] = log.scan(final=True)
            report["events"] = log.between(report["start"], report["end"])
            tracked = output / "tracked.json"
            snap = auto.snapshot(args, output / "after.json", paths + ([tracked] if tracked.exists() else []))
            report["after"] = auto.status(host)
        require(report["events"] and linux.same(host, exact=True) and log.imports == [plugin],
                "host or log changed")
        samples = [json.loads(line) for line in (output / "samples.jsonl").read_text().splitlines()]
        require(len(samples) >= 2 and not report.get("measurement_gap"), "incomplete samples")
        report["timing"] = timings(samples, report["events"])
        data = json.loads(args.output.read_text())
        if data.get("prompt_id"):
            http, history = api.call(args.port, "/history/" + data["prompt_id"])
            if http == 200 and data["prompt_id"] in history:
                report["result"] = api.result(history[data["prompt_id"]], include_rejection=True)
        require(not code and "result" in report, "check API outcome and recovery separately")
        after = report["after"]
        require(after and after["mode"] == "managed" and not after["error"], "unknown terminal state")
        report["owner_after"] = checkpoint(after, snap, gpu)
        check_operations(report, data, snap, env)
        report["reviewable"] = True
    except SystemExit as exc:
        report["hold"] = str(exc)
        raise
    except Exception as exc:
        report["hold"] = type(exc).__name__
        raise
    finally:
        trial.private_json(output / "summary.json", report)
    print(output, "manual review required")
    return 0


def main():
    parser = auto.case_parser(__doc__, CASES)
    parser.add_argument("--confirm", choices=list(CASES)[:-1], help="Previous case reviewed by the operator")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
