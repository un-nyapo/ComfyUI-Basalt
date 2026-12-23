import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import b4r3b as policy
from tools.b4r3a import ROOT, b3, evidence, linux, trial
from .test_b4r3a import GPU, SHA, STOPPED


class PolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        plugin = self.root / "base/custom_nodes/ComfyUI-Basalt"
        plugin.parent.mkdir(parents=True)
        plugin.symlink_to(ROOT)
        self.log = self.root / "host.log"
        self.log.write_text(f"B3 acceptance Bridge SHA {SHA}\n  0.1 seconds: {plugin}\n")
        self.e = self.root / "evidence"
        self.e.mkdir()
        trial.private_json(self.e / "environment.json", dict(host=101, start_ticks=10, default_policy="Auto",
                           model_dev=1, model_inode=20, initial=STOPPED, gpu=[dict(index="0", uuid=GPU)]))
        self.state = STOPPED
        self.jobs = {}
        self.seq = 0
        self.hold = self.fail = self.missing = False
        self.host = linux.Process(101, 1, 101, 101, 10, "S", 1000, None)
        for mock in (
            patch.object(b3, "approved_checkout", return_value=SHA),
            patch.object(Path, "samefile", return_value=True),
            patch.object(linux, "proc", return_value=self.host),
            patch.object(linux, "same", return_value=True),
            patch.object(linux, "processes", side_effect=self.processes),
            patch.object(linux, "owned_listeners", side_effect=self.listeners),
            patch.object(policy.api, "call", side_effect=self.call),
            patch.object(policy.auto, "status", side_effect=lambda host: self.state),
            patch.object(evidence, "gpu_rows", side_effect=self.gpu),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def processes(self):
        rows = [self.host]
        if pid := self.state.get("pid"):
            rows.append(linux.Process(pid, 101, pid, pid, 90, "S", 1000, None))
            rows.append(linux.Process(pid + 10, pid, pid, pid, 91, "S", 1000, None))
        return rows

    def listeners(self, *args, **kwargs):
        return [dict(port=8218, owners=[101]), dict(port=8009, owners=[self.state.get("pid")])]

    def gpu(self, query, fields):
        if self.missing:
            return None
        if query == "gpu":
            return [{"uuid": GPU, "memory.free": "61", "memory.used": "30"}]
        rows = [dict(pid="101", gpu_uuid=GPU, used_gpu_memory="3")]
        if self.state["models"] == [{"phase": "Awake"}]:
            rows.append(dict(pid=str(self.state["pid"] + 10), gpu_uuid=GPU, used_gpu_memory="20"))
        return rows

    def call(self, port, path, request=None):
        if path.startswith("/history/"):
            return 200, self.jobs
        self.assertEqual(path, "/prompt")
        n = len(self.jobs)
        expected = ("Keep", "Keep", "Sleep", "Unload", "Auto")[n]
        seed = (21, 22, 22, 23, 24)[n]
        nodes = request["prompt"]
        self.assertEqual(nodes["1"]["inputs"], dict(model="text.basalt", profile="b3-load.json",
                         context_length=8192, kv_cache="int8", vision="off", memory_policy=expected))
        self.assertEqual(nodes["2"]["inputs"]["seed"], seed)
        phase = ("Awake", "Awake", "Asleep", "Unloaded", "Asleep")[n]
        held = phase == "Asleep" or (n == 3 and self.hold)
        restart = n == 4 and self.hold
        gen = 2 if restart else 1
        pid = 300 + gen
        self.state = dict(STOPPED, phase="Ready", generation=gen, pid=pid, port=8009, selected="model",
                          models=[dict(phase=phase)], external_sleep=held)
        release = f"Managed Auto release gpu={GPU} owned_vram_mib=0 vram_free_mib=61"
        with self.log.open("a") as log:
            if restart:
                print(release, file=log)
                print("Managed Auto returned generation=1 pid=301 model=Stopped external_sleep=False", file=log)
            if not n or restart:
                print(f"Managed Auto configuration generation={gen} model_dev=1 model_inode=20 gpu=0 context=8192 kv=int8", file=log)
                print(f"Managed Vision generation={gen} mode=off", file=log)
            for route in (["/v1/load", "chat"], ["chat"], ["chat", "/sleep"],
                          ["/wake", "chat", "/v1/unload"], ["/v1/load", "chat", "/sleep"])[n]:
                self.seq += 1
                if route == "chat":
                    print(f"Basalt POST seq={self.seq} mode=managed route=/v1/chat/completions", file=log)
                    print(f"Basalt chat input seq={self.seq} seed={seed} images=0 bytes=52", file=log)
                    print("Basalt chat finish mode=managed http=200 elapsed_s=0.115", file=log)
                else:
                    print(f"Basalt POST seq={self.seq} mode=managed route={route}", file=log)
                    print(f"Managed Auto control route={route} http=200", file=log)
            if n >= 2:
                print(release, file=log)
                print(f"Managed Auto returned generation={gen} pid={pid} model={phase} external_sleep={held}", file=log)
        self.jobs[request["prompt_id"]] = dict(
            status=dict(status_str="error" if self.fail else "success",
                        messages=[["execution_cached", {"nodes": ["1"] if n == 1 else []}]]),
            outputs={"3": {"text": ["private text"]}, "4": {"text": ["private reasoning"]}})
        return 200, {"prompt_id": request["prompt_id"]}

    def stage(self, case, confirm=None):
        args = SimpleNamespace(host_pid=101, run=self.root, port=8218, model="text.basalt", profile="b3-load.json",
                               case=case, expected_sha=SHA, comfy_root=self.root, timeout=5, confirm=confirm)
        self.assertEqual(policy.run(args), 0)
        return json.loads((self.e / case / "summary.json").read_text())

    def run_sequence(self):
        previous = None
        for case in policy.CASES:
            report = self.stage(case, previous)
            self.assertTrue(report["reviewable"])
            self.assertEqual(report["owner_after"]["owned_mib"], 20 if case in ("G03", "G04") else 0)
            self.assertEqual(report["timing"]["chat_s"], 0.115)
            previous = case
        self.assertEqual(report["after"]["generation"], 1 + int(self.hold))
        a, b = (json.loads((self.root / f"{case}.json").read_text()) for case in ("G04", "G05"))
        a["1"]["inputs"]["memory_policy"] = "Sleep"
        for key in ("3", "4"):
            self.assertNotEqual(a[key]["inputs"].pop("filename_prefix"), b[key]["inputs"].pop("filename_prefix"))
        self.assertEqual(a, b)
        for path in self.e.rglob("*.*"):
            self.assertNotIn("private", path.read_text())
            self.assertNotIn("planet", path.read_text())

    def test_sequence(self):
        self.run_sequence()

    def test_surviving_hold(self):
        self.hold = True
        self.run_sequence()

    def test_explicit_failure_blocks_next_case_even_after_return(self):
        self.stage("G03")
        self.stage("G04", "G03")
        self.fail = True
        with self.assertRaisesRegex(SystemExit, "API outcome"):
            self.stage("G05", "G04")
        summary = json.loads((self.e / "G05/summary.json").read_text())
        self.assertFalse(summary["reviewable"])
        self.assertEqual(summary["events"][-1]["kind"], "returned")
        with self.assertRaisesRegex(SystemExit, "prior result"):
            self.stage("G06", "G05")
        self.assertEqual(len(self.jobs), 3)

    def test_confirmation_and_continuity(self):
        self.stage("G03")
        with self.assertRaises(SystemExit):
            self.stage("G04")
        with self.log.open("a") as log:
            print("Basalt POST seq=3 mode=managed route=/sleep", file=log)
        with self.assertRaisesRegex(SystemExit, "continuity"):
            self.stage("G04", "G03")
        self.assertEqual(len(self.jobs), 1)

    def test_unresolved_gpu_pid_and_missing_keep_residency(self):
        self.stage("G03")
        snap = json.loads((self.e / "G03/after.json").read_text())
        snap["compute_by_session"].pop()
        with self.assertRaisesRegex(SystemExit, "residency"):
            policy.checkpoint(self.state, snap, GPU)
        snap["compute_by_session"].append(dict(pid="999", gpu_uuid=GPU, used_gpu_memory="20"))
        with self.assertRaisesRegex(SystemExit, "unresolved GPU"):
            policy.checkpoint(self.state, snap, GPU)

    def test_unload_recovery_cannot_replace_requested_operation(self):
        self.stage("G03")
        self.stage("G04", "G03")
        self.stage("G05", "G04")
        report = self.stage("G06", "G05")
        data = json.loads((self.e / "G06/api.json").read_text())
        for op in data["operations"]:
            if op["kind"] == "control" and op["fields"][0] == "/v1/unload":
                op["fields"][1] = "503"
        with self.assertRaisesRegex(SystemExit, "explicit operation"):
            policy.check_operations(report, data, {}, {})

    def test_changed_owner_stops_before_post(self):
        self.stage("G03")
        self.state = dict(self.state, pid=302)
        with self.assertRaisesRegex(SystemExit, "prior result"):
            self.stage("G04", "G03")
        self.assertEqual(len(self.jobs), 1)

    def test_missing_measurement(self):
        self.missing = True
        with self.assertRaisesRegex(SystemExit, "snapshot"):
            self.stage("G03")
        self.assertFalse(self.jobs)

    def test_estimates(self):
        events = [dict(kind="post", offset=120, fields=["1", "managed", "/wake"]),
                  dict(kind="control", offset=140, fields=["/wake", "200"])]
        samples = [dict(elapsed_s=i * 0.6, offset=x) for i, x in enumerate([120, 130, 140, 150])]
        self.assertEqual(policy.timings(samples, events),
                         dict(observation_s=1.8, mean_interval_s=0.6, control_estimates_s={"/wake": 1.2}))
        self.assertEqual(policy.timings(samples[::3], events)["control_estimates_s"], {})
