import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from basalt_bridge.integration.models import profile_load_settings
from tools.b2_acceptance import api
from tools.b2_acceptance.__main__ import (
    CASES, Trial, _cache_result, _interrupt_case, _model_settings, _reuse_result,
    managed_graph, package, stage_profile, write_report,
)
from tools.b2_acceptance.operations import OperationLog


class AcceptanceTests(unittest.TestCase):
    def test_c01_archive_uses_only_the_redacted_report_and_has_checksum(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = Path(temporary) / "b2-result-example"
            result.mkdir()
            (result / "private-comfy.log").write_text("private prompt token")
            outcomes = {key: ("未実施", "no hardware in test") for key in CASES}
            write_report(result, {"bridge_sha": "a" * 40}, {"check": {"success": False}}, outcomes)
            archive = package(result)
            with tarfile.open(archive) as reader:
                self.assertEqual({Path(item.name).name for item in reader},
                                 {"environment.json", "observations.json", "report.md", "results.json"})
                result_json = reader.extractfile(f"{result.name}/results.json")
                self.assertEqual(len(json.load(result_json)), 14)
            expected = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(archive.with_suffix(".gz.sha256").read_text().split()[0], expected)

    def test_c02_result_records_types_and_cache_without_forwarding_text(self):
        graph = api.graph("model.basalt", profile="default", sampling="custom")
        self.assertEqual(graph["2"]["inputs"]["sampling_mode.top_k"], 20)
        self.assertEqual(graph["3"]["inputs"]["text"], ["2", 0])
        self.assertEqual(graph["4"]["inputs"]["text"], ["2", 1])
        result = api.result({
            "outputs": {"3": {"text": ["private generated text"]}, "4": {"text": ["secret"]}},
            "status": {"status_str": "success", "messages": [["execution_cached", {"nodes": ["1", "2"]}]]},
        })
        self.assertEqual(result, {"success": True, "interrupted": False, "text_present": True,
                                  "reasoning_is_string": True, "cached_nodes": ["1", "2"], "condition": None})

    def test_c03_trial_requires_its_owned_loopback_listener(self):
        with tempfile.TemporaryDirectory() as temporary:
            trial = Trial(Path(temporary), {}, {}, {})
            trial.handle = type("StubHandle", (), {"identity": type("StubHost", (), {"pid": 42})()})()
            row = {"port": trial.port, "address": "127.0.0.1", "inode": 12, "owners": [42]}
            with patch("tools.b2_acceptance.__main__.linux.owned_listeners", return_value=[row]):
                self.assertEqual(trial.identity_listeners(), [row])
            with patch("tools.b2_acceptance.__main__.linux.owned_listeners", return_value=[dict(row, owners=[43])]):
                self.assertEqual(trial.identity_listeners(), [])


def _post(sequence, route=api.CHAT):
    return f"Basalt POST seq={sequence} mode=managed route={route}\n"


def _event(kind, *fields):
    return {"kind": kind, "fields": list(fields)}


def _run(events, *, cache=False, interrupted=False):
    status = {
        "success": not interrupted, "interrupted": interrupted, "text_present": not interrupted,
        "reasoning_is_string": not interrupted, "cached_nodes": ["2"] if cache else [],
    }
    cursor = {"offset": 0, "post_sequence": 2, "issues": []}
    return {"operations": events, "result": status, "before": {"operation_cursor": cursor},
            "after": {"operation_cursor": cursor}, "interrupt_dispatched": interrupted}


class ReviewAcceptanceTests(unittest.TestCase):
    def test_r03_profile_uses_shared_precedence_and_preserves_only_load_values(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            model = root / "unbound.basalt"
            model.touch()
            profile = root / "distributed.json"
            profile.write_text(json.dumps({"version": 2, "server": {"port": 9999},
                                           "engine": {"gpu": "0", "max-context": 8192, "kv": "fp8"},
                                           "models": [{"model": model.name, "kv": "nvfp4", "alias": "Unbound",
                                                       "vision": 0}]}))
            baseline = _model_settings({"context_length": 8192}, {"model": model, "profile": profile})
            self.assertEqual(baseline, {"profile": {"gpu": "0", "max-context": 8192, "kv": "nvfp4"},
                                        "context": 8192, "kv": "auto", "effective_context": 8192})
            config = {"baseline": baseline, "second": {"context": 2048, "kv": "fp16"}, "max_tokens": 1024}
            for name, alias in (("baseline.json", None), ("equivalent.json", "equivalent")):
                stage_profile(root / name, "sample.basalt", baseline["profile"], alias=alias)
            base = json.loads((root / "baseline.json").read_text())["models"][0]
            equivalent = json.loads((root / "equivalent.json").read_text())["models"][0]
            self.assertEqual(equivalent, base | {"alias": "equivalent"})
            generated = managed_graph(config)
            changed = managed_graph(config, context=4096)
            self.assertEqual(changed["1"]["inputs"], generated["1"]["inputs"] | {"context_length": 4096})
            self.assertEqual(changed["2"], generated["2"])
            self.assertEqual(generated["2"]["inputs"]["max_tokens"], 1024)
            self.assertEqual(managed_graph(config, second=True)["1"]["inputs"],
                             {"model": "second.basalt", "profile": "second.json",
                              "context_length": 2048, "kv_cache": "fp16"})

    def test_r03_staged_second_profile_resolves_its_relative_model_path(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            directory = root / "trial"
            directory.mkdir()
            (root / "main.py").touch()
            first, second = root / "first.basalt", root / "second.basalt"
            first.touch()
            second.touch()
            trial = Trial(directory, {
                "model": first, "second_model": second, "basalt_root": root,
                "basalt_python": Path("/test/python"), "comfy_root": root, "comfy_python": Path("/test/python"),
                "profile": True, "second_profile": True,
                "baseline": {"profile": {"kv": "nvfp4"}}, "second": {"profile": {"kv": "fp16"}},
            }, {}, {})
            with (
                patch("tools.b2_acceptance.__main__.subprocess.Popen", side_effect=OSError("fixture launch")),
                self.assertRaisesRegex(OSError, "fixture launch"),
            ):
                trial.__enter__()
            models = directory / "models" / "basalt"
            self.assertEqual(profile_load_settings(models / "baseline.json", first), {"kv": "nvfp4"})
            self.assertEqual(profile_load_settings(models / "second.json", second), {"kv": "fp16"})

    def test_r04_operation_cursor_survives_more_than_100_records_and_large_log(self):
        with tempfile.TemporaryDirectory() as area:
            log = Path(area) / "host.log"
            log.write_text("".join(_post(n) for n in range(1, 131)))
            reader = OperationLog(log)
            before = reader.scan()
            with log.open("a") as stream:
                stream.write(_post(131, "/wake"))
                stream.write(("private content " * 5000 + "\n") * 10)
                stream.write(_post(132))
            after = reader.scan(final=True)
            self.assertFalse(after["issues"])
            self.assertEqual([event["fields"][0] for event in reader.between(before, after)], ["131", "132"])
            self.assertEqual(len(reader.records), 132)
            self.assertNotIn("private content", repr(reader.records))
            self.assertEqual(reader.between(after, reader.scan(final=True)), [])

    def test_r04_truncation_replacement_and_sequence_gap_make_empty_untrustworthy(self):
        for damage in ("truncate", "replace", "sequence_gap", "partial_line", "rewrite"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as area:
                log = Path(area) / "host.log"
                log.write_text(_post(1))
                reader = OperationLog(log)
                before = reader.scan()
                if damage == "truncate":
                    log.write_text("")
                elif damage == "replace":
                    moved = log.with_suffix(".old")
                    log.rename(moved)
                    log.write_text(_post(1))
                elif damage == "rewrite":
                    log.write_text(_post(9) + _post(10))
                else:
                    with log.open("a") as stream:
                        stream.write(_post(3) if damage == "sequence_gap" else _post(2).strip())
                after = reader.scan(final=True)
                self.assertTrue(after["issues"])
                self.assertIsNone(reader.between(before, after))

    def test_r04_g05_rejects_reload_after_sleep_and_holds_for_safety_fallback(self):
        previous = _run([_event("returned", "3", "22", "Asleep", "True")])
        awakened = _run([_event("post", "3", "managed", "/wake"), _event("post", "4", "managed", api.CHAT),
                         _event("returned", "3", "22", "Asleep", "True")])
        loaded = _run([_event("post", "3", "managed", "/v1/load"), _event("post", "4", "managed", api.CHAT),
                       _event("returned", "3", "22", "Asleep", "True")])
        fallback = _run([_event("post", "2", "managed", "/v1/unload"),
                         _event("returned", "3", "22", "Unloaded", "False")])
        self.assertEqual(_reuse_result(previous, awakened)[0], "PASS")
        self.assertEqual(_reuse_result(previous, loaded)[0], "FAIL")
        self.assertEqual(_reuse_result(fallback, loaded)[0], "保留")
        self.assertEqual(_reuse_result(previous, _run(None))[0], "保留")

    def test_r04_g09_needs_zero_post_and_complete_positive_controls(self):
        regular = _run([_event("post", "2", "managed", api.CHAT)])
        self.assertIn("推論・制御0件", _cache_result(regular, _run([], cache=True), regular)[1])
        self.assertEqual(_cache_result(regular, _run([_event("post", "3", "managed", "/sleep")], cache=True),
                                       regular)[0], "FAIL")
        self.assertIn("判定できません", _cache_result(regular, _run(None, cache=True), regular)[1])

    def test_r04_g12_requires_vram_and_runtime_before_allowing_resume(self):
        from unittest.mock import Mock

        config = {"baseline": {"context": 8192, "kv": "nvfp4", "effective_context": 8192},
                  "max_tokens": 1024, "interrupt_max_tokens": 2048}
        cancelled = _run([_event("post", "2", "managed", api.CHAT),
                          _event("returned", "3", "22", "Asleep", "True")], interrupted=True)
        cancelled["after"].update(runtime=[{"generation": 3, "pid": 22, "phase": "Ready",
                                            "error": None, "models": "[('Asleep', True, False)]",
                                            "external_sleep": "True"}], memory={"compute_mib": []}, processes=[],
                                  observed_processes=[{"pid": 24, "session": 22}])
        resumed = _run([_event("post", "3", "managed", api.CHAT)])
        for leaked in (True, False):
            with self.subTest(leaked=leaked):
                trial = Mock()
                trial.submit.side_effect = [cancelled, resumed]
                pre_resume = cancelled["after"] | {"memory": {"compute_mib": [
                    {"pid": "24", "used_gpu_memory": "90"}] if leaked else []}}
                trial.snapshot.return_value = pre_resume
                observations = {}
                result = _interrupt_case(trial, observations, config)
                self.assertEqual(result[0], "保留" if leaked else "PASS")
                self.assertEqual(trial.submit.call_count, 1 if leaked else 2)
                interrupt_graph = trial.submit.call_args_list[0].args[0]
                self.assertEqual(interrupt_graph["1"]["inputs"]["profile"], "baseline.json")
                self.assertEqual(interrupt_graph["2"]["inputs"]["max_tokens"], 2048)
                if not leaked:
                    self.assertIs(trial.submit.call_args_list[1].kwargs["before"], pre_resume)


class SupplementTests(unittest.TestCase):
    def test_group_a_preflight_holds_missing_aliased_and_identical_inputs(self):
        from tools.b2_acceptance.supplement import prerequisites

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            a = root / "a.basalt"
            b = root / "b.basalt"
            a.write_bytes(b"model-A")
            b.symlink_to(a)
            common = {"model": a, "profile": True, "max_tokens": 32,
                      "baseline": {"profile": {"kv": "int8"}, "context": 0, "kv": "auto",
                                   "effective_context": 8192}}
            self.assertIn("second_profile", prerequisites(common, ("G02",), None)["G02"])
            config = common | {"second_model": b, "second_profile": True, "second": common["baseline"]}
            self.assertIn("内容が異なる", prerequisites(config, ("G02",), None)["G02"])
            b.unlink()
            b.write_bytes(a.read_bytes())
            self.assertIn("内容が異なる", prerequisites(config, ("G02",), None)["G02"])
            b.write_bytes(b"model-B")
            self.assertEqual(prerequisites(config, ("G02",), None), {})
            self.assertNotEqual(*[identity[:2] for identity in config["model_identities"]])

    def test_kv_guard_keeps_resume_blocked_and_preflight_is_pinned(self):
        from unittest.mock import Mock
        from tools.b2_acceptance.supplement import group_kv, prerequisites
        from tools.b1_acceptance.trial import Held

        profile = {"profile": {"gpu": 0, "kv": "int8", "max-context": 8192},
                   "context": 0, "kv": "auto", "effective_context": 8192}
        config = {"model": Path(__file__), "profile": True, "baseline": profile, "max_tokens": 32}
        self.assertIn("固定 SHA", prerequisites(config, ("G03",), "unverified")["G03"])
        cursor = {"post_sequence": 3, "issues": [], "offset": 50}
        snapshot = {"operation_cursor": cursor, "runtime": [{"phase": "Error", "pid": None}],
                    "processes": [], "listeners": [], "observed_processes": [], "memory": {"compute_mib": None}}
        bad = {"operations": [], "result": {"success": False, "published_outputs": 0,
                                            "cached_nodes": [], "rejection": "registration"}, "after": snapshot}
        baseline = {"after": snapshot}
        for supported, submits in ((["int8", "f32"], 1), (["int8"], 2)):
            with self.subTest(supported=supported):
                trial = Mock(config=config)
                trial.submit.side_effect = [baseline, bad]
                trial.snapshot.return_value = snapshot
                with (
                    patch("tools.b2_acceptance.supplement.configuration"),
                    patch("tools.b2_acceptance.supplement.advertised_kv", return_value=supported),
                    self.assertRaises(Held),
                ):
                    group_kv(trial, {})
                self.assertEqual(trial.submit.call_count, submits)

    def test_rejection_evidence_preserves_only_fixed_classes_and_output_counts(self):
        result = api.result({"status": {"messages": [["execution_error", {
            "exception_type": "fixture.BasaltError",
            "exception_message": "registration: Basalt rejected model registration. private value",
        }]]}}, include_rejection=True)
        self.assertEqual(result["rejection"], "registration")
        self.assertEqual(result["published_outputs"], 0)
        self.assertNotIn("private value", repr(result))

    def test_fault_cases_use_real_http_without_any_external_process_control(self):
        from tools.b2_acceptance.faults import external_case
        from tests.test_external_recheck import InterruptProcessingException

        with tempfile.TemporaryDirectory() as temporary:
            rows = {}
            for case in ("before_send", "disconnect", "invalid_response", "comfy_interrupt"):
                with self.subTest(case=case):
                    external_case(Path(temporary), rows, case, InterruptProcessingException)
                    self.assertEqual(rows[case]["process_operations"], 0)
                    self.assertNotIn("test-external-secret", repr(rows))

    def test_failed_managed_release_has_stop_error_and_never_resumes(self):
        from tools.b2_acceptance.faults import managed_unverified

        with tempfile.TemporaryDirectory() as temporary:
            rows = {}
            managed_unverified(Path(temporary), rows)
            attempt = rows["managed_release_unverified"]
            self.assertEqual(attempt["code"], "stop")
            self.assertFalse(attempt["resumed"])
            self.assertIsNone(attempt["after_teardown"]["pid"])
