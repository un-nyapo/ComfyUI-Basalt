import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from basalt_bridge.integration.memory_observation import GPURow, GPUUsage, NVMLObservationError, RAM
from basalt_bridge.types import BasaltError, ErrorCode
from tools.b4_plan_evidence import details
from tools.b4_probe import Capture, TrialStop, _GIB, _minimum, _passive, main
from tests.test_planning import UUID, response


class PlanEvidenceTests(unittest.TestCase):
    def test_negative_plan_does_not_drop_the_breakdown(self):
        doc = response()
        doc["memory"]["verdict"] = "no"
        doc["memory"]["why"] = "the experts need 20 GiB of RAM, 16 GiB is available"
        result = details(json.dumps(doc).encode(), 0, UUID)
        mem = result["memory"]
        self.assertEqual(mem["why"], doc["memory"]["why"])
        self.assertEqual(mem["verdict"], "no")
        self.assertEqual(mem["cards"][0], doc["memory"]["cards"][0])
        self.assertEqual(mem["host"]["available"], 100)
        self.assertEqual(result["devices"], [{"smi": 0, "visible": 0, "uuid": UUID}])

    def test_unsupported_and_private_paths_are_distinct(self):
        doc = response()
        doc["model"] = "/home/private/app"
        doc["notes"] = ["API secret"]
        doc["memory"] = None
        doc["memory_reason"] = "fixture: this model's start sizes its memory as it allocates, with no dry run"
        clean = details(json.dumps(doc).encode(), 0, UUID)
        self.assertEqual(clean["memory_reason"], doc["memory_reason"])
        doc["memory_reason"] = "cannot open /home/private/app"
        doc["cards"][0]["token"] = "private-token"
        rejected = details(json.dumps(doc).encode(), 2, UUID)
        self.assertEqual(rejected["memory_reason"], "[redacted]")
        combined = json.dumps([clean, rejected])
        for private in ("/home/private", "API secret", "private-token"):
            self.assertNotIn(private, combined)

    def test_unreadable_and_invalid_responses_are_safe_to_collect(self):
        source = response()
        source["memory"] = None
        source["memory_reason"] = "/home/user: its free memory cannot be read"
        self.assertEqual(details(json.dumps(source).encode(), 0, UUID)["memory_reason"],
                         "CUDA free memory could not be read")
        self.assertEqual(details(b"not json", 2, UUID), {"exit_code": 2, "decoded": False})


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.log = io.StringIO()
        self.capture = Capture(self.log)

    def rows(self):
        return [json.loads(line) for line in self.log.getvalue().splitlines()]

    def test_completion_requires_all_phases_and_release(self):
        self.capture.phases.update(("before", "after"))
        self.capture.output = True
        self.capture.recovery = "confirmed"
        self.assertEqual(self.capture.finish("complete", plan_status="unsupported"), 3)
        self.assertEqual(self.rows()[-1]["missing"], ["during"])
        self.capture.phases.add("during")
        self.assertEqual(self.capture.finish("complete", plan_status="capacity_refused"), 0)
        self.assertEqual(self.rows()[-1]["plan_status"], "capacity_refused")
        self.capture.recovery = "unverified"
        self.assertEqual(self.capture.finish("recovery_unverified"), 2)
        self.assertEqual(self.rows()[-1]["missing"], ["gpu_release"])

    def test_passive_timeout_cannot_complete(self):
        args = SimpleNamespace(watch_pid=None, seconds=0.001)
        ram, gpu = RAM(20 * _GIB, (), (), False), GPUUsage(16 * _GIB, 8 * _GIB, 8 * _GIB, ())
        sensor = Mock()
        sensor.snapshot.return_value = gpu
        with (patch("tools.b4_probe.read_ram", return_value=ram),
              patch("tools.b4_probe.time.monotonic", side_effect=(0, 1)),
              patch("sys.stdout", new_callable=io.StringIO)):
            self.assertEqual(_passive(args, self.capture, sensor, SimpleNamespace(uuid=UUID)), 3)
        self.assertEqual(self.rows()[-1]["reason"], "passive_window_elapsed")
        self.assertIn("after", self.rows()[-1]["missing"])

    def test_near_exit_sample_requires_a_live_native_pid_or_gpu_row(self):
        sensor = Mock()
        total, free = 16 * _GIB, 8 * _GIB
        ram = RAM(24 * _GIB, (), (), False)
        with patch("tools.b4_probe.read_ram", return_value=ram), patch.object(Path, "exists", return_value=False):
            sensor.snapshot.return_value = GPUUsage(total, free, total - free, ())
            self.capture.sample(sensor, UUID, "during", 559)
            self.assertIsNone(self.capture.last_during)
            self.assertEqual(self.rows()[-1]["phase"], "exit_edge")
            sensor.snapshot.return_value = GPUUsage(total, free, total - free, (GPURow(559, 2, 1024, True, False),))
            self.capture.sample(sensor, UUID, "during", 559)
            self.assertEqual(self.rows()[-1]["seq"], self.capture.last_during)

    def test_cgroup_paths_never_appear_in_observation(self):
        private = Path("/home/private/user-foo.slice")
        ram = RAM(22 * _GIB, ((private, 100),), (((private, "high"), 0),), False,
                  (((True, "0:26", private, 2), "max", None),))
        sensor = Mock()
        sensor.snapshot.return_value = GPUUsage(16 * _GIB, 9 * _GIB, 7 * _GIB, ())
        with patch("tools.b4_probe.read_ram", return_value=ram):
            self.capture.sample(sensor, UUID, "before")
        self.assertNotIn("/home", self.log.getvalue())
        self.assertEqual(self.rows()[-1]["charges"], [[1, 100]])
        self.assertEqual(self.rows()[-1]["limits"], [[1, 2, "max", None]])

    def test_vram_safety_stop_and_missing_sensor_are_distinct(self):
        ram, gpu = RAM(20 * _GIB, (), (), False), GPUUsage(16 * _GIB, _GIB, 15 * _GIB, ())
        with self.assertRaises(TrialStop) as safety:
            _minimum(ram, gpu, 16, 2)
        self.assertEqual(safety.exception.outcome, "safety_stop")
        self.assertEqual(safety.exception.message, "vram_floor")
        sensor = Mock()
        sensor.snapshot.side_effect = BasaltError(ErrorCode.VRAM, "/home/private")
        with patch("tools.b4_probe.read_ram", return_value=ram), self.assertRaises(TrialStop) as observed:
            self.capture.sample(sensor, UUID, "before")
        self.assertEqual(observed.exception.outcome, "observation_unavailable")
        self.assertNotIn("/home", str(observed.exception))


    def test_nvml_evidence_keeps_the_failure_reason_and_values(self):
        sensor = Mock()
        ram = RAM(20 * _GIB, (), (), False)
        for reason, api, status, counts in (
            ("api_failure", "nvmlDeviceGetMemoryInfo_v2", 13, None),
            ("uuid_mismatch", "nvmlDeviceGetUUID", None, None),
            ("memory_accounting", "nvmlDeviceGetMemoryInfo_v2", None, {"total": 110, "free": 30, "reserved": 10, "used": 75}),
            ("process_observation", None, None, None),
        ):
            sensor.snapshot.side_effect = NVMLObservationError(reason, api=api, status=status, counts=counts)
            with (self.subTest(reason=reason), patch("tools.b4_probe.read_ram", return_value=ram),
                  self.assertRaises(TrialStop) as stopped):
                self.capture.sample(sensor, UUID, "after")
            self.assertEqual((stopped.exception.outcome, stopped.exception.message), ("observation_unavailable", reason))
            row = self.rows()[-2]
            self.assertEqual((row["event"], row["phase"], row["reason"], row["api"], row["status"], row["counts"]),
                             ("nvml_error", "after", reason, api, status, counts))


class CommandLineTests(unittest.TestCase):
    def test_standalone_probe_does_not_inherit_comfy_root(self):
        settings = {"comfy_root": "/previous/modified-comfy", "basalt_root": "/basalt", "basalt_python": "/venv/python"}
        argv = ["b4_probe", "probe", "--settings", "old.json", "--output", "/evidence/probe.jsonl",
                "--basalt-source", "/source", "--model", "/text.basalt", "--context", "2048", "--kv", "int8"]
        for extra, expected in (([], None), (["--comfy-root", "/explicit"], Path("/explicit"))):
            with (self.subTest(extra=extra), patch("sys.argv", argv + extra),
                  patch("tools.b4_probe.read_settings", return_value=settings),
                  patch("tools.b4_probe.os.open"), patch("tools.b4_probe.os.fdopen", return_value=io.StringIO()),
                  patch("tools.b4_probe.run", return_value=0) as run, patch("sys.stdout", new_callable=io.StringIO)):
                self.assertEqual(main(), 0)
            args = run.call_args.args[0]
            self.assertEqual(args.comfy_root, expected)
            self.assertEqual((args.root, args.python), (Path("/basalt"), Path("/venv/python")))
