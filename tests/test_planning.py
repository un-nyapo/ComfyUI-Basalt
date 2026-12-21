import dataclasses
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from basalt_bridge.integration.memory_observation import GPUUsage, RAM
from basalt_bridge.integration.planning import (Command, Estimate, PlanBudget, ProbeRecoveryError,
                                                Qualification, command_for, parse_result, profile_identity, run_probe)
from basalt_bridge.integration.process import _file_identity
from basalt_bridge.types import BasaltError, ErrorCode

UUID = "GPU-11111111-1111-1111-1111-111111111111"


def response():
    return {"arch": "fixture", "error": "", "devices": UUID, "mode": "",
            "cards": [{"token": UUID, "visible": 0, "smi": 0}],
            "memory": {"kv": "int8", "context": 8192, "verdict": "ram", "why": "",
                       "cards": [{"role": "main", "device": 0, "visible": 0, "reclaimed": 0,
                                  "used": 80, "reserve": 10, "free": 100, "total": 200,
                                  "weights": 50, "kv": {"bytes": 10}, "workspace": 5,
                                  "runtime": 5, "vision": 0, "experts": {"bytes": 10}}],
                       "host": {"total": 20, "expert_bytes": 15, "ple": 0, "pinned": 5, "available": 100}}}


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.command = Command((), {}, UUID, 0, "int8", 8192)

    def test_effective_private_command(self):
        config = {"version": 2, "server": {"image-remote-only": True, "totals-file": "off"},
                  "models": [{"model": "/model.basalt", "vision": "off", "gpu": "3",
                              "kv": "int8", "max-context": 8192, "ram-reserve-mib": 2048}]}
        plan = SimpleNamespace(executable="/bin/basalt", environment=(), vision="off", gpu=3,
                               config_json=json.dumps(config))
        command = command_for(plan, UUID.lower(), 0)
        self.assertEqual(command.argv, ("/bin/basalt", "--serve", "--model", "/model.basalt", "--gpu", "0",
                                        "--ram-reserve-mib", "2048", "--max-context", "8192", "--kv", "int8", "--gpu-plan"))
        self.assertEqual(command.environment, {"CUDA_VISIBLE_DEVICES": UUID, "CUDA_DEVICE_ORDER": "PCI_BUS_ID"})
        plan.vision = "dynamic"
        with self.assertRaises(BasaltError) as raised:
            command_for(plan, UUID.lower(), 0)
        self.assertIs(raised.exception.code, ErrorCode.UNSUPPORTED)

    def test_shipped_profile_and_pack_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = root / "data" / "profiles"
            profiles.mkdir(parents=True)
            profile = profiles / "test.prof"
            executable = root / "basalt"
            model = root / "model.basalt"
            for path in (profile, executable, model):
                path.write_bytes(b"fixture")
            executable.chmod(0o700)
            plan = SimpleNamespace(root=root, executable=executable,
                                   files=(_file_identity(executable, "exe"), (), _file_identity(model, "pack")),
                                   config_json=json.dumps({"models": [{"model": str(model)}]}))
            before = profile_identity(plan)
            profile.write_bytes(b"changed size")
            self.assertNotEqual(profile_identity(plan), before)
            model.write_bytes(b"changed pack")
            with self.assertRaisesRegex(BasaltError, "binary or model changed"):
                profile_identity(plan)

    def test_parse_and_distinguish_refusals(self):
        valid = response()
        self.assertEqual(parse_result(json.dumps(valid).encode(), 0, self.command), Estimate(90, 20, 100))
        unsupported = dict(valid, memory=None, memory_reason=(
            "fixture: this model's start sizes its memory as it allocates, with no dry run"))
        self.assertIsNone(parse_result(json.dumps(unsupported).encode(), 0, self.command))
        cases = (
            (dict(valid, memory=None, memory_reason="cannot read GPU"), ErrorCode.RESPONSE, 0),
            (dict(valid, memory=None, memory_reason="CUDA 0: its free memory cannot be read"), ErrorCode.OBSERVATION, 0),
            (dict(valid, error="native launch error"), ErrorCode.EXITED, 2),
            (dict(valid, devices="GPU-other"), ErrorCode.OWNERSHIP, 0),
            (dict(valid, memory=dict(valid["memory"], context=16384)), ErrorCode.CONFLICT, 0),
            (dict(valid, memory=dict(valid["memory"], verdict="no", why="shortage")), ErrorCode.CAPACITY, 0),
            (dict(valid, memory=dict(valid["memory"], cards=[dict(valid["memory"]["cards"][0], reclaimed=1)])),
             ErrorCode.RESPONSE, 0),
        )
        for document, code, status in cases:
            with self.subTest(code=code), self.assertRaises(BasaltError) as raised:
                parse_result(json.dumps(document).encode(), status, self.command)
            self.assertIs(raised.exception.code, code)
        with self.assertRaises(BasaltError) as raised:
            parse_result(b"{invalid", 0, self.command)
        self.assertIs(raised.exception.code, ErrorCode.RESPONSE)

    def test_budget_does_not_double_count_and_dies_with_observations(self):
        ram = RAM(150, (), (), False)
        qualification = Qualification(None, (), (), (), 5, 6, 30, 105, extra_ram=4, extra_vram=20, ram_drift=4, vram_growth=2)
        budget = PlanBudget(Estimate(90, 20, 100), qualification, ram, 110, 200)
        self.assertEqual((budget.ram, budget.vram), (30, 110))
        budget.verify(ram, GPUUsage(200, 110, 90, ()))
        with self.assertRaisesRegex(BasaltError, "GPU observations have expired"):
            budget.verify(ram, GPUUsage(200, 109, 91, ()))
        budget.verify(dataclasses.replace(ram, available=154), GPUUsage(200, 112, 88, ()))
        with self.assertRaisesRegex(BasaltError, "GPU observations have expired"):
            budget.verify(ram, GPUUsage(200, 113, 87, ()))
        for amount in (145, 155):
            with self.assertRaisesRegex(BasaltError, "RAM observations have expired"):
                budget.verify(dataclasses.replace(ram, available=amount), GPUUsage(200, 110, 90, ()))
        with self.assertRaisesRegex(BasaltError, "RAM observations have expired"):
            budget.verify(dataclasses.replace(ram, limits=("different cgroup",)), GPUUsage(200, 110, 90, ()))


class ProcessTests(unittest.TestCase):
    def run_native(self, script, check, released, *, duration=2, observe=lambda pid: None, on_output=None):
        plan = SimpleNamespace(root=Path.cwd())
        command = Command((sys.executable, "-c", script), os.environ.copy(), UUID, 0, "int8", 8192)
        return run_probe(plan, command, time.monotonic() + duration, check, observe, released, on_output=on_output)

    def test_real_child_exit_and_recovery_observation(self):
        seen = []

        def released(pid, started):
            self.assertGreater(started, 0)
            self.assertFalse(Path(f"/proc/{pid}").exists())
            seen.append(pid)
            return True

        self.assertEqual(self.run_native(f"print({json.dumps(response())!r})", lambda: None, released),
                         Estimate(90, 20, 100))
        self.assertEqual(len(seen), 1)

    def test_cancel_reaps_owned_process_before_return(self):
        sampled = []
        recovered = []

        def check():
            if sampled:
                raise BasaltError(ErrorCode.CANCELLED, "fixture interrupted")

        with self.assertRaises(BasaltError) as raised:
            self.run_native("import time; time.sleep(30)", check,
                            lambda pid, started: recovered.append(pid) or True, observe=sampled.append)
        self.assertIs(raised.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(sampled, recovered)
        self.assertFalse(Path(f"/proc/{recovered[0]}").exists())

    def test_deadline_retains_error_only_with_confirmed_recovery(self):
        for recovered in (True, False):
            with self.subTest(recovered=recovered), self.assertRaises(BasaltError) as raised:
                self.run_native("import time; time.sleep(30)", lambda: None, lambda *args: recovered, duration=0.25)
            if recovered:
                self.assertIs(raised.exception.code, ErrorCode.DEADLINE)
            else:
                self.assertIsInstance(raised.exception, ProbeRecoveryError)

    def test_unregistered_architecture_is_distinguished_from_an_invalid_plan(self):
        warning = "--model: architecture is 'fixture', no model adapter is registered for it (known: another)"
        script = f"import sys; print({warning!r}, file=sys.stderr); sys.exit(2)"
        with self.assertRaises(BasaltError) as failure:
            self.run_native(script, lambda: None, lambda *args: True)
        self.assertEqual(failure.exception.code, ErrorCode.MODEL_UNSUPPORTED)

    def test_diagnostic_output_remains_available_if_recovery_is_unverified(self):
        doc = response()
        doc["memory"].update(verdict="no", why="insufficient capacity")
        captured = []
        with self.assertRaises(ProbeRecoveryError):
            self.run_native(f"print({json.dumps(doc)!r})", lambda: None, lambda *args: False,
                            on_output=lambda raw, code: captured.append((json.loads(raw), code)))
        self.assertEqual(captured, [(doc, 0)])

    def test_unconfirmed_recovery_overrides_success(self):
        with self.assertRaises(ProbeRecoveryError):
            self.run_native(f"print({json.dumps(response())!r})", lambda: None, lambda *args: False)
