"""Observe one legacy Managed Auto generation on an operator-started ComfyUI host."""

import argparse
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
from types import SimpleNamespace

from . import b3_acceptance as b3, b3_fixtures
from .b1_acceptance import evidence, linux, trial
from .b2_acceptance import api
from .b2_acceptance.checks import _events, _routes
from .b2_acceptance.operations import OperationLog

APPROVED = "99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4"
ROOT = Path(__file__).resolve().parents[1]
INTERVAL = 0.5
SEEDS = {"G01": 11, "G02": 12}


def graph(case, model, profile, prefix, *, seed=None):
    # B-3 G02 is a Vision case. Only read its legacy G01, without creating images.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        b3_fixtures.make_graphs(path, model, profile, model, profile, "sample")
        nodes = json.loads((path / "G01.json").read_text())
    nodes["1"]["inputs"].update(context_length=8192, kv_cache="int8")
    nodes["2"]["inputs"]["seed"] = SEEDS[case] if seed is None else seed
    for key in ("3", "4"):
        save = nodes[key]["inputs"]
        save["filename_prefix"] = save["filename_prefix"].replace("basalt-b3/G01", f"{prefix}/{case}")
    return nodes


# Keep B-2/B-3 parsing and verdicts unchanged. R-2 prepare now ends in a boolean.
EXTRA = {
    "vision": r"Managed Vision generation=(\d+) mode=(off|dynamic)",
    "prepare": r"Managed Auto prepare gpu=(gpu-[a-f0-9-]{36}) vram_free_mib=(\d+) "
               r"ram_available_mib=(\d+) waking=(True|False)",
    "eviction": r"Managed Auto eviction estimated_bytes=(\d+) ram_available_bytes=(\d+) vram_free_mib=(\d+)",
    "reconcile": r"Managed Auto ((?:sleep|unload) requires reconciliation|could not verify HTTP recovery) \(([a-z_]{1,32})\)\.",
    "state": r"managed (Starting|Ready|Stopping|Stopped) generation=(\d+) pid=(\d+|None) port=(\d+|None) "
             r"models=\[(?:\('(Unloaded|Loading|Awake|Asleep|Unknown|Error)', (?:True|False|None), (?:True|False|None)\))?\] "
             r"external_sleep=(True|False|None)",
}


class AutoLog(OperationLog):
    def __init__(self, path):
        super().__init__(path)
        self.imports = []

    def _record(self, line, position):
        if match := re.search(r"\d+\.\d+ seconds: (.+)$", line):
            path = Path(match[1])
            if path.name == "ComfyUI-Basalt" or (path / "basalt_bridge/runtime.py").is_file():
                self.imports.append(path)
        super()._record(line, position)
        for kind, pattern in EXTRA.items():
            if match := re.search(r"\b" + pattern + "$", line):
                self.records.append(dict(kind=kind, offset=position, fields=list(match.groups())))
                break


def status(host):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(30)
        client.connect(os.path.join(os.environ["COMFYUI_BASALT_TEST_SOCKET_DIR"], "control.sock"))
        if trial.peer(client)[:2] != (host.pid, os.geteuid()) or not linux.same(host, exact=True):
            raise SystemExit("wrong trial socket or host generation")
        client.sendall(b"status")
        reply = json.loads(client.recv(256 * 1024))
    selected = reply.get("state", {}).get("selected")
    model = selected if re.fullmatch("basalt-[a-f0-9]{32}", selected or "") else None
    return trial.reply_fields(reply, model).get("state")


def sample(host, log, tracked):
    cursor = log.scan()
    rows = linux.processes()
    roots = [host, *(r for r in rows if r.generation in tracked)]
    current = linux.family(rows, roots)
    tracked.update((r.generation, r) for r in current)
    pids = {r.pid for r in current}
    ram = Path("/proc/meminfo").read_text()
    available = re.search(r"^MemAvailable:\s+(\d+)", ram, re.M)
    free = evidence.gpu_rows("gpu", ("uuid", "memory.free"))
    gpu = evidence.gpu_rows("compute-apps", ("pid", "gpu_uuid", "used_gpu_memory"))
    return dict(at=evidence.now(), offset=cursor["offset"], sequence=cursor["post_sequence"],
                available_kib=int(available[1]) if available else None,
                free_mib={r["uuid"].lower(): int(r["memory.free"]) for r in free or [] if r["memory.free"].isdigit()},
                compute=None if gpu is None else [r for r in gpu if r["pid"].isdigit() and int(r["pid"]) in pids])


def observe(args, host, log, output, report, *, validate_sample=None):
    tracked = {}
    report.update(sample_count=0, min_available_kib=None, min_free_mib={})
    done = threading.Event()

    def collect():
        start = time.monotonic()
        try:
            row = sample(host, log, tracked)
        except (OSError, ValueError):
            row = {"at": evidence.now(), "unavailable": True}
        row["elapsed_s"] = round(start - origin, 3)
        report["sample_count"] += 1
        if row.get("available_kib") is not None:
            value = row["available_kib"]
            minimum = report["min_available_kib"]
            report["min_available_kib"] = value if minimum is None else min(value, minimum)
        minima = report["min_free_mib"]
        for gpu, value in row.get("free_mib", {}).items():
            minima[gpu] = min(minima.get(gpu, value), value)
        print(json.dumps(row), file=stream, flush=True)
        if validate_sample and not validate_sample(row):
            report["measurement_gap"] = True

    def monitor():
        try:
            while not done.wait(INTERVAL):
                collect()
        except Exception:
            report["measurement_gap"] = True
            raise

    origin = time.monotonic()
    with (output / "samples.jsonl").open("x") as stream:
        collect()
        if report.get("measurement_gap"):
            raise SystemExit("HOLD: initial measurement unavailable")
        worker = threading.Thread(target=monitor)
        worker.start()
        try:
            return b3.capture(args)
        finally:
            done.set()
            worker.join()
            collect()
            trial.private_json(output / "tracked.json", dict(bridge_sha=args.expected_sha,
                               boot_id=report["identity"]["boot_id"], processes=linux.records(tracked.values())))


def snapshot(args, path, previous):
    b3.snapshot(SimpleNamespace(output=path, expected_sha=args.expected_sha, pid=[args.host_pid],
                                previous=previous, listen_port=[args.port]))
    return json.loads(path.read_text())


def review(before, after, data, snapshot, result):
    """Necessary evidence only. The operator still reviews GPU residency and local text."""
    if not before or not after or after["mode"] != "managed" or after["error"]:
        return False
    previous = before["models"][0]["phase"] if before["models"] else None
    restart = before["phase"] == "Stopped" or (previous == "Unloaded" and before["external_sleep"])
    expected = "/wake" if previous == "Asleep" else "/v1/load"
    routes = _routes(data)
    returned = _events(data, "returned")
    finishes = _events(data, "chat_finish")
    if not (result["success"] and result["text_present"] and result["reasoning_is_string"]):
        return False
    if "2" in result["cached_nodes"] or routes[:2] != [expected, api.CHAT]:
        return False
    if routes[2:] not in ([], ["/sleep"], ["/v1/unload"], ["/sleep", "/v1/unload"]):
        return False
    if (len(finishes) != 1 or finishes[0][:2] != ["managed", "200"]
            or [expected, "200"] not in _events(data, "control")
            or any(fields[1] != "managed" for fields in _events(data, "post"))):
        return False
    # Unload with a remaining hold may first release the old owner before Load.
    milestones = [r["kind"] for r in data["operations"] if r["kind"] in ("chat_finish", "returned")
                  or (r["kind"] == "memory" and r["fields"][0] == "release")]
    if milestones[-3:] != ["chat_finish", "memory", "returned"]:
        return False
    if not snapshot["compute_observation_available"] or not snapshot["memory"]["vram_mib"]:
        return False
    generation, pid, phase, held = returned[-1]
    if (int(generation) != after["generation"] or after["generation"] != before["generation"] + int(restart)
            or (not restart and before.get("pid") != int(pid))):
        return False
    owner = [r for r in snapshot["processes"] if r["session"] == int(pid)]
    pids = {pid, *(str(r["pid"]) for r in owner)}
    if any(r["pid"] in pids and not r["used_gpu_memory"].isdigit() for r in snapshot["compute_by_session"]):
        return False
    if phase == "Stopped":
        return after["phase"] == "Stopped" and not after.get("pid") and not owner
    return (after["phase"] == "Ready" and after.get("pid") == int(pid)
            and [m["phase"] for m in after["models"]] == [phase] and str(after["external_sleep"]) == held
            and (phase != "Asleep" or held == "True")
            and any(r["pid"] == int(pid) and r["identity_still_current"] for r in owner)
            and any(r["port"] == after["port"] and int(pid) in r["owners"] for r in snapshot["listeners"]))


def begin(args, report):
    run = args.run.resolve(strict=True)
    bridge = b3.approved_checkout(args.expected_sha)
    plugin = run / "base/custom_nodes/ComfyUI-Basalt"
    args.log = run / "host.log"
    host = linux.proc(args.host_pid)
    if (not host or not host.live or plugin.resolve(strict=True) != ROOT
            or not (Path("/proc") / str(host.pid) / "fd/1").samefile(args.log)):
        raise SystemExit("verify the trial host, log and Bridge import path")
    log = AutoLog(args.log)
    start = log.scan()
    if start["issues"] or log.imports != [plugin]:
        raise SystemExit("check the Bridge import path, duplicate imports and host log")
    before = status(host)
    identity = dict(bridge_sha=bridge, approved_sha=APPROVED, bridge_path=str(ROOT),
                    host_pid=host.pid, start_ticks=host.start_ticks, port=args.port,
                    boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    model=args.model, profile=args.profile, log_identity=list(log.identity))
    if not before or before["mode"] != "managed" or before["error"]:
        raise SystemExit("unverified log or Managed state")
    environment = json.loads((run / "evidence/environment.json").read_text())
    if (environment["host"], environment["start_ticks"], environment["default_policy"]) != (*host.generation, "Auto"):
        raise SystemExit("host or policy changed since startup")
    report.update(identity=identity, before=before, start=start, interval_after_sample_s=INTERVAL, reviewable=False)
    return host, log, plugin, environment


def run(args):
    run = args.run.resolve(strict=True)
    report = {}
    host, log, plugin, environment = begin(args, report)
    before, start, identity = report["before"], report["start"], report["identity"]
    previous = []
    if args.case == "G01":
        if before["phase"] != "Stopped" or before["generation"] or log.records:
            raise SystemExit("G01 requires a fresh Managed host")
    else:
        prior = run / "evidence/G01"
        first = json.loads((prior / "summary.json").read_text())
        required = ("before.json", "tracked.json", "after.json", "samples.jsonl", "api.json")
        if (not all((prior / name).is_file() and (prior / name).stat().st_size for name in required)
                or not args.confirm_g01 or not first.get("reviewable") or first["identity"] != identity
                or first["after"] != before or first["end"]["post_sequence"] != start["post_sequence"]
                or start["offset"] < first["end"]["offset"]):
            raise SystemExit("G02 requires verified G01 release and the same uninterrupted host")
        previous = [prior / "tracked.json", prior / "after.json"]
    output = run / "evidence" / args.case
    output.mkdir()
    args.api_graph = trial.private_json(run / f"{args.case}.json", graph(args.case, args.model, args.profile, run.name))
    args.output = output / "api.json"
    args.chats, args.seeds, args.image_counts, args.expect = 1, [str(SEEDS[args.case])], ["0"], "success"
    try:
        snapshot(args, output / "before.json", previous)
        try:
            code = observe(args, host, log, output, report)
        finally:
            tracked = output / "tracked.json"
            snap = snapshot(args, output / "after.json", previous + ([tracked] if tracked.exists() else []))
        report["after"] = status(host)
        data = json.loads(args.output.read_text())
        if not code:
            http, history = api.call(args.port, "/history/" + data["prompt_id"])
            report["result"] = api.result(history[data["prompt_id"]], include_rejection=True)
            report["reviewable"] = http == 200 and review(before, report["after"], data, snap, report["result"])
    finally:
        report["end"] = log.scan(final=True)
        report["events"] = log.between(start, report["end"])
        if report["reviewable"]:
            events = {"operations": report["events"]}
            for generation, dev, inode, gpu, context, kv in _events(events, "config"):
                if ((int(dev), int(inode)) != (environment["model_dev"], environment["model_inode"])
                        or (context, kv) != ("8192", "int8") or [generation, "off"] not in _events(events, "vision")):
                    report["reviewable"] = False
            if (args.case == "G01" and not _events(events, "config")) or _routes(events) != _routes(data):
                report["reviewable"] = False
        if (not report["events"] or not linux.same(host, exact=True) or not report.get("min_free_mib")
                or report.get("min_available_kib") is None or log.imports != [plugin]):
            report["reviewable"] = False
        trial.private_json(output / "summary.json", report)
    print(output, "manual review required" if report["reviewable"] else "HOLD")
    return int(not report["reviewable"])


def case_parser(description, cases):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("case", choices=cases)
    parser.add_argument("run", type=Path)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--host-pid", required=True, type=int)
    parser.add_argument("--comfy-root", required=True, type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--profile", required=True)
    parser.set_defaults(timeout=1800)
    return parser


def main():
    parser = case_parser(__doc__, SEEDS)
    parser.add_argument("--confirm-g01", action="store_true", help="Operator verified G01 output, ownership and GPU release")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
