import hashlib
import io
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from basalt_bridge.integration.http import BasaltClient, PostRoute, ReadRoute
from basalt_bridge.integration.memory_observation import GPUUsage, RAM
from basalt_bridge.types import BasaltError, ErrorCode, ModelPhase
from tools.b4_probe import Capture, TrialStop
from tools.b4_stage2 import (_CHAT, _GIB, _initial_guard, _expected, _kv_snapshot, _read_bounds,
                             _read_initial_budget, _sequence, stage2)


class Stage2Tests(unittest.TestCase):
    def test_stage1_gemma_budget_holds_before_any_server_start(self):
        source, bridge = "basalt-source", "bridge-head"
        config = {k: None for k in ("context", "kv", "vision", "gpu", "ram_reserve_mib", "cuda_device_order",
                                    "native_uuid", "logical_device", "serve", "shipped_profiles")}
        config.update(context=4096, kv="fp8", binary={"sha256": "binary"}, model={"sha256": "pack"})
        total, free = 17_094_934_528, 16_111_960_064
        rows = [
            {"event": "begin", "stage": "probe", "bridge_sha": bridge, "basalt_source_sha": source},
            {"event": "configuration", **config},
            {"event": "environment", "driver": "620.70.06", "uuid": "gpu-test"},
            {"event": "sample", "phase": "before", "gpu_total_bytes": total},
            {"event": "native_plan", "plan": {"device_matches": True, "memory": {
                "context": 4096, "kv": "fp8", "verdict": "fits", "host": {"total": 2_013_265_920},
                "cards": [{"used": 13_620_388_096, "reserve": 1_073_741_824, "total": 16_664_559_616,
                           "free": 15_884_484_608, "reclaimed": 0,
                           "kv": {"bytes": 0, "full": 553_648_128, "per_token": 4096}}]}}},
            {"event": "gpu_release", "confirmed": True},
            {"event": "end", "outcome": "complete", "plan_status": "supported", "recovery": "confirmed"},
        ]
        out = io.StringIO()
        sensor = Mock()
        sensor.snapshot.return_value = GPUUsage(total, free, total - free, ())
        with tempfile.TemporaryDirectory() as root:
            plan = Path(root) / "stage1.jsonl"
            plan.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args = SimpleNamespace(stage1_log=plan, execute=True, seconds=1, initial_through="load")
            with (patch("tools.b4_probe.read_ram", return_value=RAM(48 * _GIB, (), (), False)),
                  patch("tools.b4_stage2.Runtime") as runtime):
                self.assertEqual(stage2(args, Capture(out), sensor, (), SimpleNamespace(uuid="gpu-test", index=0),
                                        source, "620.70.06", bridge, b"v0.7.3", (None, None, None, (), config)), 3)
            runtime.assert_not_called()
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]["reason"], "plan_and_safety_floor_do_not_fit")
        self.assertEqual(events[-2]["plan_vram_bytes"] + 2 * _GIB, 17_395_261_696)

    def test_source_review_accepts_load_only_and_cannot_authorize_repeats(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "review.txt"
            source.write_bytes(b"source review fixture")
            bounds = Path(root) / "bounds.json"
            operations = {name: {"ram_bytes": 3, "vram_bytes": 5} for name in ("startup", "load", "shutdown")}
            data = {"stage1_sha256": "stage1", "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "basis": "source_reviewed", "operations": operations}
            bounds.write_text(json.dumps(data))
            bounds.chmod(0o600)
            self.assertEqual(_read_initial_budget(bounds, source, "stage1", ("load",)),
                             {"startup": (3, 5), "load": (3, 5), "shutdown": (3, 5)})
            with self.assertRaises(BasaltError):
                _read_initial_budget(bounds, source, "stage1", ("load", "chat"))
            with self.assertRaises(BasaltError):
                _read_bounds(bounds, source, "stage1")
            source.write_bytes(b"changed")
            with self.assertRaises(BasaltError):
                _read_initial_budget(bounds, source, "stage1", ("load",))

    def test_initial_guard_retains_cleanup_room(self):
        trace = SimpleNamespace(capture=Capture(io.StringIO()))
        budget = {"load": (2 * _GIB, 3 * _GIB), "shutdown": (_GIB, _GIB)}
        ram = RAM(19 * _GIB, (), (), False)
        with self.assertRaises(TrialStop) as stopped:
            _initial_guard(trace, budget, "load", ram, GPUUsage(16 * _GIB, 5 * _GIB, 11 * _GIB, ()), 0)
        self.assertEqual(stopped.exception.message, "initial_operation_or_recovery_budget")
        _initial_guard(trace, budget, "load", ram, GPUUsage(16 * _GIB, 6 * _GIB, 10 * _GIB, ()), 0)

    def test_kv_metrics_are_allowlisted_and_require_an_owned_client(self):
        body = {"hardware": {"gpus": [{"index": 0, "vram_parts": {"kv": 100}},
                                      {"index": 1, "vram_parts": {"kv": 200}}]},
                "live": {"kv": {"used_tokens": 2, "capacity_tokens": 15}}, "requests": ["private input"]}
        self.assertEqual(_kv_snapshot(body, 1), {"kv_backing_bytes": 200, "active_tokens": 2, "capacity_tokens": 15})
        self.assertIsNone(_kv_snapshot(body, 2)["kv_backing_bytes"])
        client = BasaltClient("http://127.0.0.1:1", None)
        with patch.object(client, "_dial") as dial, self.assertRaises(BasaltError) as rejected:
            client.get(ReadRoute.METRICS, 1)
        self.assertEqual(rejected.exception.code, ErrorCode.PERMISSION)
        dial.assert_not_called()

    def test_standalone_sequence_uses_one_chat_and_explicit_lifecycle(self):
        runtime = Mock()
        runtime._child = Mock()
        runtime._transaction.return_value = nullcontext(Mock())
        runtime._ensure_plan.return_value = SimpleNamespace(generation=1)
        client = runtime._managed_client.return_value
        chat = {"object": "chat.completion", "model": "fixture", "id": "fixture-id",
                "choices": [{"finish_reason": "stop", "index": 0,
                             "message": {"role": "assistant", "content": "fixture result"}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}}
        client.post.return_value = (200, chat)
        phases = ((ModelPhase.UNLOADED, False), (ModelPhase.AWAKE, False), (ModelPhase.AWAKE, False),
                  (ModelPhase.ASLEEP, True), (ModelPhase.AWAKE, False), (ModelPhase.UNLOADED, False),
                  (ModelPhase.AWAKE, False))
        runtime._idle.side_effect = [SimpleNamespace(models=[SimpleNamespace(phase=phase)], external_sleep=held)
                                     for phase, held in phases]
        trace = Mock(seconds=1)
        sample = (RAM(32 * _GIB, (), (), False), GPUUsage(16 * _GIB, 15 * _GIB, _GIB, ()), 0)
        trace.sample.return_value = sample

        def step(name, action, verify, required=None):
            if required:
                required(*sample)
            action(99, lambda: None, lambda: None)
            verify(99, None)
            return 0

        trace.step.side_effect = step
        _sequence(runtime, object(), SimpleNamespace(model_id="fixture"), trace, _GIB, _GIB, _GIB)
        self.assertEqual([call.args[1] for call in runtime._control.call_args_list],
                         [PostRoute.LOAD, PostRoute.SLEEP, PostRoute.WAKE, PostRoute.UNLOAD, PostRoute.LOAD])
        self.assertEqual(client.post.call_args.args[:2], (PostRoute.CHAT, {"model": "fixture", **_CHAT}))
        client.post.assert_called_once()
        trace.capture.record.assert_called_with("chat_usage", prompt_tokens=8, completion_tokens=3, total_tokens=11)

        runtime.reset_mock()
        trace.reset_mock()
        runtime._idle.side_effect = [SimpleNamespace(models=[SimpleNamespace(phase=phase)], external_sleep=held)
                                     for phase, held in phases[:2]]
        _sequence(runtime, object(), SimpleNamespace(model_id="fixture"), trace, _GIB, _GIB, 0,
                  steps=("load",), initial_budget={name: (_GIB, _GIB) for name in ("startup", "load", "shutdown")})
        self.assertEqual([call.args[1] for call in runtime._control.call_args_list], [PostRoute.LOAD])
        client.post.assert_not_called()
        self.assertEqual(_expected(("load",)), {"startup_after", "load_before", "load_during", "load_after",
                                               "shutdown_before", "shutdown_after"})
