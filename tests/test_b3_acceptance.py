import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from basalt_bridge.integration.memory_observation import GPURow, GPUUsage, NVMLObservationError, RAM
from tools import b3_acceptance
from tools.b1_acceptance.linux import Process


class AcceptanceGuards(unittest.TestCase):
    def test_rejects_wrong_or_dirty_review_checkout(self):
        with patch("tools.b3_acceptance.evidence.sha", return_value="a" * 40), patch(
                "tools.b3_acceptance.evidence.command", return_value="?? unexpected.py"):
            with self.assertRaisesRegex(SystemExit, "approved SHA"):
                b3_acceptance.approved_checkout("b" * 40)
            with self.assertRaisesRegex(SystemExit, "clean"):
                b3_acceptance.approved_checkout("a" * 40)

    def test_snapshot_correlates_previously_observed_pids_and_preserves_unknown(self):
        with tempfile.TemporaryDirectory() as area:
            output = Path(area) / "snapshot.json"
            prior = Path(area) / "earlier.json"
            owner = Process(301, 300, 301, 301, 1234, "S", 1000, (1, 2))
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            prior.write_text(json.dumps({"boot_id": boot, "bridge_sha": "a" * 40, "processes": [{
                "pid": 301, "start_ticks": 1234, "session": 301,
            }]}))
            args = SimpleNamespace(output=output, expected_sha="a" * 40, pid=[], previous=[prior], listen_port=[])
            with (patch("tools.b3_acceptance.approved_checkout", return_value=args.expected_sha),
                  patch("tools.b3_acceptance.linux.processes", return_value=[owner]),
                  patch("tools.b3_acceptance.linux.same", return_value=True),
                  patch("tools.b3_acceptance.linux.owned_listeners", return_value=[]),
                  patch("tools.b3_acceptance.system_memory", return_value={}),
                  patch("tools.b3_acceptance.evidence.gpu_rows", return_value=[
                      {"pid": "301", "gpu_uuid": "gpu-test", "used_gpu_memory": "8"},
                      {"pid": "999", "gpu_uuid": "gpu-test", "used_gpu_memory": "20"},
                  ]) as gpu):
                b3_acceptance.snapshot(args)
                captured = json.loads(output.read_text())
                self.assertEqual(captured["previous_identities"], [[301, 1234]])
                self.assertEqual([row["pid"] for row in captured["compute_by_session"]], ["301"])
                output.unlink()
                gpu.return_value = None
                b3_acceptance.snapshot(args)
                unavailable = json.loads(output.read_text())
                self.assertFalse(unavailable["compute_observation_available"])
                self.assertIsNone(unavailable["compute_by_session"])

    def test_memory_boundary_preserves_pid_identity_and_redacts_cgroup_paths(self):
        owner = Process(301, 300, 301, 301, 1234, "S", 1000, (1, 2))
        group = Path("/private/user/cgroup")
        ram = RAM(10, ((group, 4),), (((group, "oom"), 0),), False,
                  (((True, "0:1", group, 17), "20", 14),))
        gpu = GPUUsage(32, 27, 5, (GPURow(301, 1234, 5, True, False),))
        with (patch("tools.b3_acceptance.read_ram", return_value=ram),
              patch("tools.b3_acceptance.linux.same", return_value=True),
              patch("tools.b3_acceptance.NVIDIA") as nvml):
            nvml.return_value.snapshot.return_value = gpu
            captured, verified = b3_acceptance.memory_boundary("gpu-test", [301], {301: owner})
            self.assertTrue(verified)
            self.assertEqual(captured["ram"][0]["groups"][0]["events"], {"oom": 0})
            self.assertEqual(captured["gpu"]["rows"][0]["started"], 1234)
            self.assertEqual(captured["gpu"]["free"], 27)
            self.assertNotIn(str(group), json.dumps(captured))
            nvml.return_value.snapshot.side_effect = NVMLObservationError("memory_accounting")
            captured, verified = b3_acceptance.memory_boundary("gpu-test", [301], {})
            self.assertFalse(verified)
            self.assertIsNone(captured["ram"][0]["available_bytes"])
            self.assertIsNone(captured["gpu"])
            self.assertEqual(captured["gpu_error"]["reason"], "memory_accounting")
