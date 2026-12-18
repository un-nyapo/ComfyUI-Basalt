"""Submit one B-3 API graph and record sanitized local acceptance evidence."""

import argparse
import json
import platform
import re
import time
from pathlib import Path

from .b1_acceptance import evidence
from .b2_acceptance import api
from .b2_acceptance.operations import OperationLog


def capture(args):
    bridge = evidence.sha(Path(__file__).resolve().parents[1])
    if bridge != args.expected_sha:
        raise SystemExit("expected SHA does not match the Bridge checkout")
    if args.output.exists():
        raise SystemExit("choose a new evidence path")
    graph = json.loads(args.api_graph.read_text(encoding="utf-8"))
    log = OperationLog(args.log)
    before = log.scan()
    if before["issues"]:
        raise SystemExit("cannot read a continuous Bridge log; use the current ComfyUI session log")
    report = {"bridge_sha": bridge, "comfy_sha": evidence.sha(args.comfy_root), "kernel": platform.release(),
              "started_at": evidence.now(), "before": before, "memory_before": evidence.memory()}

    def call(path, request=None):
        return api.call(args.port, path, request)

    def finish():
        report["ended_at"] = evidence.now()
        report["memory_after"] = evidence.memory()
        report["after"] = log.scan(final=True)
        report["operations"] = log.between(before, report["after"])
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
            entry = api.history(call, job, time.monotonic() + args.timeout)
            result = api.result(entry)
            report["outcome"] = ("success" if result["success"] else
                                 "interrupted" if result["interrupted"] else "execution_error")
            report["output_nodes"] = len(entry.get("outputs", {}))
            report["cached_node_count"] = sum(
                len(event.get("nodes", ())) for name, event in entry["status"].get("messages", ())
                if name == "execution_cached")
    except (OSError, ValueError, TimeoutError, KeyError):
        # Keep proof of any attempted POST without recording HTTP or prompt data.
        pass
    finally:
        finish()
    chats = [row for row in report["operations"] or [] if row["kind"] == "post" and row["fields"][2] == api.CHAT]
    return int(report["operations"] is None or report["outcome"] != args.expect or len(chats) != args.chats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("api_graph", type=Path)
    parser.add_argument("output", type=Path, help="New JSON evidence path")
    parser.add_argument("--comfy-root", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--port", type=int, default=8188)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--chats", type=int, required=True, help="Expected number of chat POSTs")
    parser.add_argument("--expect", choices=("success", "rejected", "interrupted", "execution_error"), default="success")
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.expected_sha) or not 0 < args.port <= 65535 or args.chats < 0:
        parser.error("check SHA, port, and expected chat count")
    if not 0 < args.timeout < float("inf"):
        parser.error("timeout must be positive and finite")
    return capture(args)


if __name__ == "__main__":
    raise SystemExit(main())
