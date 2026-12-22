"""Submit one manually gated Memory Control graph to the isolated 3C host."""

import hashlib
import json
import re
from types import SimpleNamespace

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
            line = log.readline(end - offset)
            require(line.endswith(b"\n"), "truncated trace")
            if b"B4R3C " in line:
                record = json.loads(line.split(b"B4R3C ", 1)[1])
                records.append(dict(record, offset=offset))
    return records


def check_execution(case, job, entry, records, prior, nodes):
    operation, seed, _, _ = CASES[case]
    executed = entry["prompt"][2]
    require(entry["prompt"][1] == job and executed.keys() == nodes.keys()
            and all(executed[k]["class_type"] == node["class_type"] and executed[k]["inputs"] == node["inputs"]
                    for k, node in nodes.items()), "submitted graph changed")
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


def check_operations(report, data, env):
    case = report["case"]
    _, seed, routes, phase = CASES[case]
    before, after = report["before"], report["after"]
    records = report["trace"]
    events = dict(operations=report["events"])
    require(after["mode"] == "managed" and not after["error"] and not _events(events, "reconcile"),
            "Managed state or recovery")
    require(_routes(events) == _routes(data) == routes
            and all(mode == "managed" for _, mode, _ in _events(events, "post"))
            and report["end"]["post_sequence"] == report["start"]["post_sequence"] + len(routes),
            "unexpected POST sequence")
    finishes = _events(events, "chat_finish")
    require([row[:2] for row in finishes] == [["managed", "200"]] * routes.count(api.CHAT)
            and _events(events, "control") == [[r, "200"] for r in routes if r != api.CHAT],
            "wrong Chat or control response")
    for record in records[-3:]:
        check_state(record, after)
    if seed is None:
        require(before == after == env["initial"] and not report["events"] and not data["operations"],
                "unexpected activity on unstarted Runtime")
        for record in records[:2]:
            check_state(record, before)
        return

    restart = case == "G12" and before["external_sleep"]
    starting = case == "G09" or restart
    generation = before["generation"] + int(starting)
    require(after["generation"] == generation, "generation changed")
    config = [str(generation), str(env["model_dev"]), str(env["model_inode"]), env["gpu"][0]["index"],
              "8192", "int8"]
    require(_events(events, "config") == ([config] if starting else [])
            and _events(events, "vision") == ([[str(generation), "off"]] if starting else []),
            "unexpected startup, model or settings")
    owner = before if case == "G13" else after
    if not starting and case != "G13":
        require(all(before[k] == after[k] for k in ("pid", "port", "selected"))
                and report["owner_before"] == report["owner_after"],
                "Managed identity changed")
    if phase == "Stopped":
        require(after["phase"] == phase and not after.get("port") and not after.get("selected")
                and after["external_sleep"] is None, "incomplete stop")
    else:
        require(after["phase"] == "Ready" and after["models"][0]["phase"] == phase, "wrong model state")
    # Keep must have finished in Awake before the first Control instruction.
    active = dict(owner, models=[dict(phase="Awake")], external_sleep=False)
    for record in records[:-3]:
        check_state(record, before if case == "G10" else active)
    if case == "G10":
        require(after == before, "Sleep no-op changed state")

    releases = [row for row in _events(events, "memory") if row[0] == "release"]
    returns = [[str(generation), str(owner["pid"]), phase, str(after["external_sleep"] or False)]]
    if restart:
        returns.insert(0, [str(before["generation"]), str(before["pid"]), "Stopped", "False"])
    require(_events(events, "returned") == returns and len(releases) == len(returns)
            and all(row[1] == report["gpu"] and row[2].startswith("owned_vram_mib=0 ") for row in releases),
            "GPU release or owner mismatch")

    # Use the same log's byte positions for both Runtime and fixture boundaries.
    milestones = [(r["offset"], r["event"]) for r in records]
    for event in report["events"]:
        kind = event["kind"]
        if kind in ("config", "post", "control", "chat_finish", "returned"):
            milestones.append((event["offset"], kind))
        elif kind == "memory" and event["fields"][0] == "release":
            milestones.append((event["offset"], "release"))
    expected = ["release", "returned"] if restart else []
    if starting:
        expected += ["config"]
    if routes:
        expected += ["post", "control", "post", "chat_finish"]
    if case == "G12":
        expected += ["list"]
    expected += ["enter", "call"]
    if len(routes) == 3:
        expected += ["post", "control"]
    expected += ["release", "returned", "done", "return", "receive"]
    require([kind for _, kind in sorted(milestones)] == expected, "out-of-order operation or receipt")


def snapshot(args, path, previous, state):
    ports = [args.port]
    if state.get("port"):
        ports.append(state["port"])  # Still inspect the socket even if its owner disappeared.
    auto.b3.snapshot(SimpleNamespace(output=path, expected_sha=args.expected_sha, pid=[args.host_pid],
                                     previous=previous, listen_port=ports))
    return read(path)


def checkpoint(report, state, snap):
    identity = report["identity"]
    pid = identity["host_pid"]
    require(any(r["pid"] == pid and r["start_ticks"] == identity["start_ticks"] and r["identity_still_current"]
                for r in snap["processes"])
            and [r["owners"] for r in snap["listeners"] if r["port"] == identity["port"]] == [[pid]],
            "missing trial host or exclusive listener")
    require(all(r["identity_still_current"] for r in snap["processes"]), "unverified process identity")
    owner = policy.checkpoint(state, snap, report["gpu"])
    if owner:
        supervisor = next(r["ppid"] for r in snap["processes"] if r["pid"] == owner["pid"])
        require(any(r["pid"] == r["session"] == supervisor and r["ppid"] == pid and r["identity_still_current"]
                    for r in snap["processes"]), "missing Managed supervisor")
        owner["supervisor"] = supervisor
        owner["supervisor_start_ticks"] = next(r["start_ticks"] for r in snap["processes"] if r["pid"] == supervisor)
        require([r["owners"] for r in snap["listeners"] if r["port"] == state["port"]] == [[owner["pid"]]],
                "ambiguous Managed listener")
    return owner


def check_absent(state, earlier, snap):
    leader = state["pid"]
    rows = [r for item in earlier for r in item["processes"]]
    supervisors = {r["ppid"] for r in rows if r["pid"] == leader}
    sessions = supervisors | {leader}
    pids = {r["pid"] for r in rows if r["session"] in sessions}
    require(len(supervisors) == 1 and sessions <= pids
            and not any(r["pid"] in pids or r["session"] in sessions for r in snap["processes"])
            and not any(r["port"] == state["port"] or pids.intersection(r["owners"]) for r in snap["listeners"])
            and snap["compute_observation_available"]
            and not any(int(r["pid"]) in pids for r in snap["compute_by_session"]), "old Managed owner remains")


def read(path):
    return json.loads(path.read_text())


def snapshots(directory, cases):
    return [directory / case / name for case in cases for name in SNAPS]


def check_samples(report, output, before, after):
    rows = [json.loads(line) for line in (output / "samples.jsonl").read_text().splitlines()]
    tracked = read(output / "tracked.json")
    host = report["identity"]["host_pid"]
    require(len(rows) == report["sample_count"] >= 2 and not report.get("measurement_gap")
            and any(r["pid"] == host and r["start_ticks"] == report["identity"]["start_ticks"]
                    for r in tracked["processes"])
            and rows[0]["sequence"] == report["start"]["post_sequence"]
            and rows[-1]["sequence"] == report["end"]["post_sequence"], "missing samples or tracking")
    report["timing"] = policy.timings(rows, report["events"])
    if report["case"].startswith("G08"):
        known = {(p["pid"], p["start_ticks"]) for p in before["processes"]}
        require(all((p["pid"], p["start_ticks"]) in known for item in (tracked, after) for p in item["processes"])
                and before["listeners"] == after["listeners"]
                and all(int(r["pid"]) == host for item in (before, after) for r in item["compute_by_session"])
                and all(int(r["pid"]) == host for row in rows for r in row["compute"]),
                "unexplained child, listener or compute during standalone Control")
    else:
        owner = report["owner_before"] if report["case"] == "G13" else report["owner_after"]
        require(any(p["pid"] == owner["pid"] and p["start_ticks"] == owner["start_ticks"]
                    for p in tracked["processes"]), "untracked Managed process")


def run(args):
    case = args.case
    prior_cases = list(CASES)[:list(CASES).index(case)]
    previous = prior_cases[-1] if prior_cases else None
    require(args.confirm == previous, "review the immediately preceding case")
    root = args.run.resolve(strict=True)
    directory = root / "evidence"
    require(re.fullmatch(r"b4r3c-[a-zA-Z0-9]{8}", root.name) and not directory.is_symlink()
            and (args.model, args.profile) == ("text.basalt", "b3-load.json"), "wrong trial or model")
    output = directory / case
    output.mkdir()
    operation, seed, routes, _ = CASES[case]
    report = dict(case=case, confirmed=previous, operation=operation, seed=seed, reviewable=False)
    try:
        require({p.name for p in directory.glob("G*") if p.is_dir()} == {*prior_cases, case}
                and all((directory / c / f).stat().st_size for c in prior_cases for f in FILES),
                "foreign or incomplete evidence")
        host, log, plugin, env = auto.begin(args, report)
        require((plugin.parent / "b4r3c_fixture.py").resolve(strict=True) == auto.ROOT / "tools/b4r3c_fixture.py",
                "verify the isolated 3C fixture")
        require(len(env["gpu"]) == 1 and env["initial"]["phase"] == "Stopped"
                and not env["initial"]["generation"] and not env["initial"].get("port")
                and not env["initial"].get("selected") and env["initial"]["external_sleep"] is None,
                "verify initial state and GPU")
        report["gpu"] = env["gpu"][0]["uuid"].lower()
        policy.prior_case(output, report, log, env)
        prior = read(directory / previous / "summary.json") if previous else {}
        cursor = prior["end"]["offset"] if previous else 0
        require(not trace(args.log, cursor, report["start"]["offset"]), "unexpected earlier trial activity")
        paths = snapshots(directory, prior_cases)
        before = auto.snapshot(args, output / "before.json", paths)
        report["owner_before"] = checkpoint(report, report["before"], before)
        require(report["owner_before"] == prior.get("owner_after"), "previous owner changed")
        nodes = graph(case, args.model, args.profile)
        if case == "G10":
            require(read(root / "G09.json") == graph("G09", args.model, args.profile), "changed G09 graph")
        args.api_graph = trial.private_json(root / f"{case}.json", nodes)
        args.output = output / "api.json"
        args.chats, args.expect = routes.count(api.CHAT), "success"
        args.seeds, args.image_counts = [str(seed)] * args.chats, ["0"] * args.chats

        def measured(row):
            return (row.get("available_kib") is not None and report["gpu"] in row.get("free_mib", {})
                    and row.get("compute") is not None
                    and all(r["used_gpu_memory"].isdigit() for r in row["compute"]))

        try:
            code = auto.observe(args, host, log, output, report, validate_sample=measured)
        finally:
            report["end"] = log.scan(final=True)
            report["events"] = log.between(report["start"], report["end"])
            tracked = output / "tracked.json"
            sources = paths + [output / "before.json"] + ([tracked] if tracked.exists() else [])
            after = snapshot(args, output / "after.json", sources, report["before"])
            report["after"] = auto.status(host)
        require(report["events"] is not None and log.imports == [plugin] and linux.same(host, exact=True)
                and report["after"], "host, log or status unavailable")
        report["trace"] = trace(args.log, report["start"]["offset"], report["end"]["offset"])
        data = read(args.output)
        require(not code and data["outcome"] == "success", "check API and attempted operations")
        job = data["prompt_id"]
        http, history = api.call(args.port, "/history/" + job)
        require(http == 200 and job in history, "missing prompt history")
        report["result"] = check_execution(case, job, history[job], report["trace"], prior, nodes)
        trial.private_json(root / f"{case}-local.json", history[job]["outputs"]["6"]["text"])
        report["owner_after"] = checkpoint(report, report["after"], after)
        check_operations(report, data, env)
        check_samples(report, output, before, after)
        if case == "G13" or (case == "G12" and report["before"]["external_sleep"]):
            check_absent(report["before"], [read(p) for p in sources], after)
        report["reviewable"] = True
    except (Exception, SystemExit) as exc:
        report["hold"] = str(exc) if isinstance(exc, SystemExit) else type(exc).__name__
        raise
    finally:
        trial.private_json(output / "summary.json", report)
    print(output, "manual review required")
    return 0


def verify_exit(directory):
    final = read(directory / "exit.json")
    tracked = set()
    for path in snapshots(directory, CASES):
        require(path.is_file(), "incomplete 3C snapshots")
        item = read(path)
        require(all(item[key] == final[key] for key in ("boot_id", "bridge_sha")), "boot or Bridge changed")
        tracked.update((p["pid"], p["start_ticks"]) for p in item["processes"])
    env = read(directory / "environment.json")
    require((env["host"], env["start_ticks"]) in tracked
            and sorted(tracked) == [tuple(pair) for pair in final["previous_identities"]]
            and final["compute_observation_available"] and final["compute_by_session"] == []
            and not final["processes"] and not final["listeners"], "exit tracking incomplete or resources remain")


def prepare_share(root):
    """Stage only 3C evidence for human inspection. Partial runs stay partial."""
    root = root.resolve(strict=True)
    require(re.fullmatch(r"b4r3c-[a-zA-Z0-9]{8}", root.name), "wrong trial")
    directory = root / "evidence"
    share = root / "share"
    share.mkdir()
    paths = [directory / f for f in ("environment.json", "exit.json", "exit-code.txt", "notes.txt")]
    paths += [directory / case / name for case in CASES for name in FILES]
    aliases = {}

    def alias(match):
        value = match[0].lower()
        return aliases.setdefault(value, "id-" + str(len(aliases) + 1))

    for path in paths:
        if not path.exists():
            print("missing", path.relative_to(directory))
            continue
        require(path.resolve() == path and path.is_file(), "unexpected link in evidence")
        dest = share / path.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        content = path.read_text()
        if path.name == "summary.json":
            report = json.loads(content)
            if "identity" in report:
                report["identity"]["bridge_path"] = "trial-checkout"
            content = json.dumps(report, indent=2)
        # Keep equality across files, including GPU keys and per-element digests.
        content = re.sub(r"(?i)(?:gpu-)?[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{64}",
                         alias, content)
        with dest.open("x") as stream:
            stream.write(content)
    return share


def main():
    parser = auto.case_parser(__doc__, CASES)
    parser.add_argument("--confirm", choices=list(CASES)[:-1])
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
