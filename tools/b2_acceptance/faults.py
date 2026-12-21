"""G13 runs on disposable loopback listeners and CPU fixtures."""

import json
import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from basalt_bridge import runtime as engine
from basalt_bridge.generation import chat_payload
from basalt_bridge.integration.http import BasaltClient
from basalt_bridge.types import BasaltError, ErrorCode, Phase
from tests.support import FAST, Installation
from tools.b1_acceptance import evidence, linux
from tools.b1_acceptance.__main__ import defer_interrupts
from tools.b1_acceptance.trial import Failed, Held, require

from . import api
from .fault_server import MODEL, external_server
from .operations import OperationLog

# Installed only in the dedicated CPU ComfyUI. The fixture process has no GPU engine.
CPU_ADAPTER = """
import importlib
import nodes
from server import PromptServer


class Memory:
    def track_owner(self, pid):
        pass

    def used(self, pid):
        return 0

    def prepare(self, *, waking, leader, deadline, check, admission=None):
        pass

    def confirm_admission(self, pid):
        pass

    def observe_load(self, pid):
        pass

    def finish_load(self, pid, *, waking):
        pass

    def remember_load(self):
        pass

    def remember_sleep(self, pid):
        pass

    def require_ram(self, leader=None):
        pass

    def can_sleep(self, pid):
        return True

    def released(self, pid, deadline):
        return True


def install(data):
    node = nodes.NODE_CLASS_MAPPINGS["BasaltGenerate"]
    runtime = importlib.import_module(node.__module__.rsplit(".", 1)[0] + ".runtime").get_runtime()
    runtime._memory_factory = lambda *args, **kwargs: Memory()
    return data


PromptServer.instance.add_on_prompt_handler(install)
NODE_CLASS_MAPPINGS = {}
"""


@contextmanager
def audit(path, row):
    logger = logging.getLogger("basalt_bridge.runtime")
    handler = logging.FileHandler(path, encoding="utf-8")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    reader = OperationLog(path)
    row["before"] = reader.scan()
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(level)
        row["after"] = reader.scan(final=True)
        row["operations"] = reader.between(row["before"], row["after"])


def state_fields(state):
    return {"phase": state.phase.value, "generation": state.generation, "pid": state.pid,
            "port": state.port, "error": state.error.value if state.error else None}


def payload(model):
    return chat_payload(model, "", "Reply with one short sentence.", 32, {"sampling_mode": "model_default"}, 0)


def external_case(directory, rows, case, interrupt_type):
    behavior = {"before_send": "invalid_json", "disconnect": "disconnect",
                "invalid_response": "invalid_json", "comfy_interrupt": "no_headers"}[case]
    row = rows[case] = {}
    with external_server(behavior) as (config, requests, dispatched):
        processes = Mock()
        runtime = engine.Runtime(config, timing=replace(FAST, generate=2), processes=processes)
        original_interrupt = interrupt_type()
        original_dial = BasaltClient._dial
        dial_calls = 0
        durations = []
        observed = []
        failure_hook = runtime._external_failure
        activity = engine.external_activity

        def dial(client, deadline):
            nonlocal dial_calls
            dial_calls += 1
            if case == "before_send" and dial_calls == 2:
                raise OSError("fixture dial failure")
            return original_dial(client, deadline)

        def interrupt():
            if case == "comfy_interrupt" and dispatched.is_set():
                raise original_interrupt

        def capture(client, attempt, model_id, operation, error):
            observed.append(error)
            row["may_have_sent"] = attempt.may_have_sent
            row["matched_terminal_response"] = attempt.terminal
            failure_hook(client, attempt, model_id, operation, error)

        def recheck(client, model_id, deadline):
            started = time.monotonic()
            try:
                return activity(client, model_id, deadline)
            finally:
                durations.append({"elapsed_s": round(time.monotonic() - started, 4),
                                  "budget_s": round(deadline - started, 4)})

        caught = None
        with (
            audit(directory / f"{case}.log", row),
            patch.object(BasaltClient, "_dial", dial),
            patch.object(runtime, "_external_failure", side_effect=capture),
            patch.object(engine, "external_activity", side_effect=recheck),
        ):
            try:
                runtime.generate(MODEL, payload(MODEL), refresh=None, interrupt=interrupt)
            except (BasaltError, interrupt_type) as error:
                caught = error
        sent = case != "before_send"
        expected_requests = [["GET", "/v1/models"]]
        if sent:
            expected_requests += [["POST", api.CHAT], ["GET", "/v1/status"]]
        row.update(requests=[list(item[:2]) for item in requests], rechecks=durations, dispatched=dispatched.is_set(),
                   state=state_fields(runtime.status()), original_exception=bool(observed and caught is observed[0]),
                   comfy_interrupt=caught is original_interrupt, process_operations=len(processes.mock_calls),
                   error_code=caught.code.value if isinstance(caught, BasaltError) else None,
                   state_unknown=isinstance(caught, BasaltError) and "state is unknown" in caught.message)
        if sent and not row["dispatched"]:
            raise Held("試験用 External の送信後障害を捕捉できません")
        if row["operations"] is None:
            raise Held("External の操作区間に欠落があります")
        require(row["requests"] == expected_requests and row["process_operations"] == 0
                and row["may_have_sent"] == sent and row["original_exception"],
                "External の送信境界・再送・制御・元の例外に関する契約が一致しません")
        posts = [event["fields"] for event in row["operations"] if event["kind"] == "post"]
        require(posts == [["1", "external", api.CHAT]], "External の POST 連番が一致しません")
        if sent:
            require(row["state"]["phase"] == "Unknown" and not row["matched_terminal_response"]
                    and len(durations) == 1 and 0 < durations[0]["budget_s"] <= 4
                    and durations[0]["elapsed_s"] <= 4,
                    "完了を照合できない External 推論の状態不明・期限付き再確認に失敗")
            if case == "comfy_interrupt":
                require(row["comfy_interrupt"] and row["state"]["error"] == "cancelled",
                        "ComfyUI 標準中断のインスタンスが維持されません")
            else:
                require(row["error_code"] == "invalid_response" and row["state_unknown"],
                        "External の元の応答異常が維持されません")
        else:
            require(not durations and not row["dispatched"] and row["error_code"] == "unreachable"
                    and row["state"]["phase"] == "Disconnected", "送信前異常が送信後異常と区別されません")


def managed_unverified(directory, rows):
    root = directory / "unverified"
    root.mkdir()
    install = Installation(root)
    install.behavior("b2_disconnect_busy")
    release = Mock(return_value=False)
    memory = Mock()
    memory.released = release
    row = rows["managed_release_unverified"] = {}
    runtime = engine.Runtime(install.config(), timing=replace(FAST, load=2, generate=3, settle=0.5),
                             memory=lambda *_, **kwargs: memory)
    model = install.model
    try:
        with audit(directory / "managed_unverified.log", row):
            error = None
            try:
                runtime.generate(model, payload(model), refresh=lambda: model, interrupt=lambda: None)
            except BasaltError as exc:
                error = exc
            row.update(state=state_fields(runtime.status()), code=error.code.value if error else None,
                       gpu_release_checks=release.call_count,
                       original_response_error=isinstance(getattr(error, "__cause__", None), BasaltError)
                       and error.__cause__.code is ErrorCode.RESPONSE,
                       explicit_stop_error=bool(error and "GPU release is unverified" in error.message),
                       resumed=False)
        if not (root / "chat_disconnected").exists() or row["operations"] is None:
            raise Held("Managed の送信後障害または操作証跡を捕捉できません")
        posts = [event["fields"][2] for event in row["operations"] if event["kind"] == "post"]
        require(posts == ["/v1/load", api.CHAT] and row["state"]["phase"] == "Unknown"
                and row["code"] == "stop" and row["gpu_release_checks"] > 0 and row["original_response_error"]
                and row["explicit_stop_error"], "Managed の返却不能時の安全停止または明示エラーを確認できません")
    finally:
        # End the synthetic telemetry fault for fixture teardown only.
        release.return_value = True
        try:
            runtime.stop()
        except BasaltError:
            rows["cleanup_unverified"] = True
            raise Held("Managed 障害フィクスチャの回収を確認できません") from None
        row["after_teardown"] = state_fields(runtime.status())


def fixture_config(directory, comfy, *, behavior):
    root = directory / "fake-basalt"
    root.mkdir()
    install = Installation(root)
    install.behavior(behavior)
    opts = {"gpu": 0, "max-context": 8192, "kv": "int8"}
    return install, {"comfy_root": comfy, "comfy_python": Path(sys.executable),
                     "basalt_root": root, "basalt_python": install.python, "model": install.model_file,
                     "baseline": {"profile": opts, "context": 0, "kv": "auto", "effective_context": 8192},
                     "profile": True, "max_tokens": 32}


def managed_cache(directory, comfy, rows):
    from .__main__ import Trial
    from .checks import _returned, _returned_at, _routes, _successful, managed_graph
    from .supplement import submit

    install, config = fixture_config(directory, comfy, behavior="b2_disconnect_once")
    trial_dir = directory / "comfy"
    trial_dir.mkdir()
    termination = rows["managed_comfy"] = {}
    graph = managed_graph(config)
    trial = Trial(trial_dir, config, os.environ.copy(), termination, cpu_fixture=CPU_ADAPTER)
    try:
        with trial:
            failed = submit(trial, rows, "managed_comfy_disconnected", graph)
            if failed["operations"] is None or not (install.root / "chat_disconnected").exists():
                raise Held("ComfyUI の Managed 送信後障害または操作証跡を捕捉できません")
            result = failed["result"]
            require(_routes(failed).count(api.CHAT) == 1 and result.get("rejection") == "invalid_response"
                    and not result["success"] and result["published_outputs"] == 0
                    and not result["generated_node_cached"], "Managed 通信異常の出力非公開・元の応答異常を確認できません")
            returned = _returned(failed)
            before = rows["managed_before_retry"] = trial.snapshot()
            # The CPU double supplies telemetry for the release decision. The Linux
            # observer may lack nvidia-smi, so use the fixture's known no-GPU contract here.
            def confirmed(snapshot):
                return _returned_at(snapshot | {"memory": {"compute_mib": []}}, returned)

            if (not returned or not confirmed(failed["after"]) or not confirmed(before)
                    or before["operation_cursor"]["issues"] or before["operation_cursor"]["post_sequence"]
                    != failed["after"]["operation_cursor"]["post_sequence"]):
                raise Held("CPU フィクスチャで安全な返却を確認できません。復帰生成を見送ります")
            resumed = submit(trial, rows, "managed_comfy_same_workflow_retry", graph, before=before)
            if resumed["operations"] is None:
                raise Held("復帰生成の操作証跡に欠落があります")
            require(_successful(resumed) and not resumed["result"]["generated_node_cached"]
                    and _routes(resumed).count(api.CHAT) == 1, "同一ワークフローで失敗出力の非キャッシュを確認できません")
    finally:
        end = termination.get("termination", {})
        if trial.host and (not end or trial.host.poll() is None or end["remaining_owned_processes"]):
            rows["cleanup_unverified"] = True
        cursor = trial.operations.scan(final=True)
        rows["managed_final_cursor"] = cursor
        if cursor["issues"] and sys.exc_info()[0] is None:
            raise Held("Managed の最終操作チェックポイントに欠落があります")


def worker(directory, comfy):
    sys.path.append(str(comfy))
    sys.argv = ["ComfyUI", "--cpu"]
    from comfy import options
    options.enable_args_parsing()
    from comfy.model_management import InterruptProcessingException

    rows = {"scope": "cpu_fault_injection", "physical_gpu_measured": False}
    target = directory / "fault-evidence.json"
    cases = ("before_send", "disconnect", "invalid_response", "comfy_interrupt")
    try:
        for case in cases:
            external_case(directory, rows, case, InterruptProcessingException)
            evidence.atomic(target, json.dumps(rows, ensure_ascii=False))
        managed_unverified(directory, rows)
        evidence.atomic(target, json.dumps(rows, ensure_ascii=False))
        managed_cache(directory, comfy, rows)
        rows["outcome"] = ["PASS", "専用 CPU 障害注入で送信前後、External 状態不明・非干渉、Managed の返却・停止と非キャッシュを確認"]
    except (Held, Failed, KeyboardInterrupt, OSError, ValueError, subprocess.SubprocessError) as error:
        rows["outcome"] = ["FAIL" if isinstance(error, Failed) else "保留",
                           str(error) if isinstance(error, (Held, Failed)) else type(error).__name__]
    finally:
        evidence.atomic(target, json.dumps(rows, ensure_ascii=False))
    return 0


def exercise_faults(work, config, env, observations, root):
    directory = work / "faults"
    directory.mkdir()
    with (directory / "worker.log").open("wb") as output:
        child = subprocess.Popen([str(config["comfy_python"]), "-B", "-s", "-m", "tools.b2_acceptance.faults",
                                  str(directory), str(config["comfy_root"])],
                                 cwd=root, env=dict(env, TMPDIR=str(directory)), stdout=output,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        identity = linux.proc(child.pid)
        if identity is None or identity.ppid != os.getpid() or identity.session != child.pid:
            raise Held("障害試験プロセスの所有を照合できません")
        handle = linux.Owned(identity)
        target = directory / "fault-evidence.json"
        try:
            child.wait(timeout=360)
        finally:
            with defer_interrupts():
                try:
                    if child.poll() is None and handle.send(signal.SIGINT):
                        child.wait(timeout=50)
                finally:
                    handle.close()
                    if target.is_file():
                        observations["faults"] = json.loads(target.read_text())
                    else:
                        observations["faults"] = {}
                    rows = observations["faults"]
                    rows["worker_exit"] = child.poll()
                    if child.poll() is None:
                        rows["cleanup_unverified"] = True
    if child.returncode or "outcome" not in rows:
        return "保留", "障害試験が完了しません。ComfyUI の CPU 起動と試験証跡を確認してください"
    return tuple(rows["outcome"])


if __name__ == "__main__":
    raise SystemExit(worker(Path(sys.argv[1]), Path(sys.argv[2])))
