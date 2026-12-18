"""Submit one B-3 API graph and record sanitized local acceptance evidence."""

import argparse
from dataclasses import asdict
import json
import platform
import re
import time
from pathlib import Path

from .b1_acceptance import evidence, linux
from .b2_acceptance import api
from .b2_acceptance.operations import OperationLog


def approved_checkout(expected_sha):
    root = Path(__file__).resolve().parents[1]
    if not re.fullmatch("[0-9a-f]{40}", expected_sha) or evidence.sha(root) != expected_sha:
        raise SystemExit("approved SHA does not match the Bridge checkout")
    if evidence.command(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root) != "":
        raise SystemExit("the Bridge checkout must be clean")
    return expected_sha


def system_memory():
    result = evidence.memory()
    # No PID ownership was established for this aggregate sample.
    result.pop("compute_mib", None)
    return result


def capture(args):
    bridge = approved_checkout(args.expected_sha)
    if args.output.exists():
        raise SystemExit("choose a new evidence path")
    graph = json.loads(args.api_graph.read_text(encoding="utf-8"))
    with args.log.open("rb") as stream:
        if stream.readline(128).strip() != f"B3 acceptance Bridge SHA {bridge}".encode("ascii"):
            raise SystemExit("the ComfyUI log does not identify the approved trial launch")
    host_pid = getattr(args, "host_pid", None)
    if host_pid is not None:
        host = linux.proc(host_pid)
        if (host is None or not host.live or not any(
                item["port"] == args.port and host_pid in item["owners"]
                for item in linux.owned_listeners([host], (args.port,)))):
            raise SystemExit("the trial host PID does not own the ComfyUI API listener")
    log = OperationLog(args.log)
    before = log.scan()
    if before["issues"]:
        raise SystemExit("cannot read a continuous Bridge log; use the current ComfyUI session log")
    report = {"bridge_sha": bridge, "comfy_sha": evidence.sha(args.comfy_root), "kernel": platform.release(),
              "started_at": evidence.now(), "before": before, "memory_before": system_memory()}

    def call(path, request=None):
        return api.call(args.port, path, request)

    def finish():
        report["ended_at"] = evidence.now()
        report["memory_after"] = system_memory()
        report["after"] = log.scan(final=True)
        report["operations"] = log.between(before, report["after"])
        expected_seeds = getattr(args, "seeds", None)
        expected_images = getattr(args, "image_counts", None)
        operations = report["operations"] or []
        chats = [row["fields"][0] for row in operations if row["kind"] == "post" and row["fields"][2] == api.CHAT]
        inputs = [row["fields"] for row in operations if row["kind"] == "chat_input"]
        report["automated"] = {
            "expected_outcome": report["outcome"] == args.expect,
            "expected_chat_count": len(chats) == args.chats,
            "chat_input_seq": [row[0] for row in inputs] == chats,
            "log_continuity": report["operations"] is not None,
        }
        if expected_seeds is not None:
            report["automated"]["expected_seeds"] = [row[1] for row in inputs] == expected_seeds
        if expected_images is not None:
            report["automated"]["expected_image_counts"] = [row[2] for row in inputs] == expected_images
        with args.output.open("x", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)

    report["outcome"] = "unverified"
    try:
        status, job = api.enqueue(call, graph)
        report["enqueue_http"] = status
        if job is None:
            report["outcome"] = "rejected" if status == 400 else "unverified"
        else:
            report["prompt_id"] = job
            if job_path := getattr(args, "job_id_file", None):
                with job_path.open("x", encoding="ascii") as file:
                    file.write(job + "\n")
            entry = api.history(call, job, time.monotonic() + args.timeout)
            result = api.result(entry)
            report["outcome"] = ("success" if result["success"] else
                                 "interrupted" if result["interrupted"] else "execution_error")
            report["output_nodes"] = len(entry.get("outputs", {}))
            report["cached_node_count"] = sum(
                len(event.get("nodes", ())) for name, event in entry["status"].get("messages", ())
                if name == "execution_cached")
            for name, event in entry["status"].get("messages", ()):
                if name == "execution_error" and event.get("exception_type", "").endswith(".BasaltError"):
                    message = event.get("exception_message", "")
                    if code := re.match(r"^([a-z_]{1,32}): ", message):
                        report["basalt_error"] = code[1]
                    if message.startswith("invalid_response: Basalt returned invalid UTF-8 in assistant text or reasoning."):
                        report["invalid_utf8"] = True
                    if request_id := re.search(r"\bRequest ID (chatcmpl-[0-9a-f]{24})\.", message):
                        report["failed_request_id"] = request_id[1]
    except (OSError, ValueError, TimeoutError, KeyError):
        # Keep proof of any attempted POST without recording HTTP or prompt data.
        pass
    finally:
        finish()
    return int(not all(report["automated"].values()))


def snapshot(args):
    bridge = approved_checkout(args.expected_sha)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    earlier = [json.loads(path.read_text(encoding="utf-8")) for path in args.previous]
    if any(item.get("boot_id") != boot_id or item.get("bridge_sha") != bridge for item in earlier):
        raise SystemExit("previous snapshot has a different boot or Bridge SHA")
    rows = linux.processes()
    by_pid = {row.pid: row for row in rows}
    tracked = {(item["pid"], item["start_ticks"]): item for snap in earlier for item in snap["processes"]}
    roots = [by_pid[pid] for pid in args.pid if pid in by_pid]
    roots.extend(row for row in rows if row.generation in tracked)
    family = {row.pid: row for row in linux.family(rows, roots)}
    old_sessions = {item["session"] for item in tracked.values() if item["pid"] == item["session"]}
    family.update((row.pid, row) for row in rows if row.session in old_sessions)
    gpu = evidence.gpu_rows("compute-apps", ("pid", "gpu_uuid", "used_gpu_memory"))
    fields = [{**asdict(row), "identity_still_current": linux.same(row)} for row in family.values()]
    result = {"bridge_sha": bridge, "boot_id": boot_id, "at": evidence.now(), "processes": fields,
              "requested_pids": args.pid, "previous_identities": sorted(tracked),
              "listeners": linux.owned_listeners(family.values(), args.listen_port, all_owners=rows)
              if family or args.listen_port else [],
              "memory": system_memory(), "compute_observation_available": gpu is not None,
              "compute_by_session": None if gpu is None else [
                  row for row in gpu if row["pid"].isdigit()
                  and (int(row["pid"]) in family or any(pid == int(row["pid"]) for pid, _ in tracked))]}
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
    return 0


def main():
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "snapshot":
        parser = argparse.ArgumentParser(description="Record a trial's process identities, listeners and GPU rows.")
        parser.add_argument("output", type=Path)
        parser.add_argument("--expected-sha", required=True)
        parser.add_argument("--pid", type=int, action="append", default=[])
        parser.add_argument("--previous", type=Path, action="append", default=[])
        parser.add_argument("--listen-port", type=int, action="append", default=[])
        args = parser.parse_args(sys.argv[2:])
        if not (args.pid or args.previous) or any(pid < 1 for pid in args.pid):
            parser.error("supply a positive trial PID or a previous snapshot")
        return snapshot(args)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("api_graph", type=Path)
    parser.add_argument("output", type=Path, help="New JSON evidence path")
    parser.add_argument("--comfy-root", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--port", type=int, default=8188)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--chats", type=int, required=True, help="Expected number of chat POSTs")
    parser.add_argument("--seeds", help="Expected comma-separated wire seeds, in order")
    parser.add_argument("--image-counts", help="Expected comma-separated image counts per Chat")
    parser.add_argument("--host-pid", type=int, required=True, help="Trial ComfyUI PID owning the API listener")
    parser.add_argument("--job-id-file", type=Path, help="Save the submitted UUID for a targeted interrupt")
    parser.add_argument("--expect", choices=("success", "rejected", "interrupted", "execution_error"), default="success")
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.expected_sha) or not 0 < args.port <= 65535 or args.chats < 0:
        parser.error("check SHA, port, and expected chat count")
    if not 0 < args.timeout < float("inf"):
        parser.error("timeout must be positive and finite")
    for flag, maximum in (("seeds", 2**32 - 1), ("image_counts", 16)):
        raw = getattr(args, flag)
        if raw is not None:
            values = raw.split(",")
            if len(values) != args.chats or any(not re.fullmatch(r"[0-9]{1,10}", part) or int(part) > maximum for part in values):
                parser.error(f"{flag} must contain one non-negative integer per Chat")
            setattr(args, flag, [str(int(value)) for value in values])
    if args.job_id_file is not None and (args.job_id_file.exists() or args.job_id_file == args.output):
        parser.error("choose a new and separate job ID file")
    return capture(args)


if __name__ == "__main__":
    raise SystemExit(main())
