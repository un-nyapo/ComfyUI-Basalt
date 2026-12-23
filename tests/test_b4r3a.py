import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools import b4r3a as auto

GPU = "gpu-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
STOPPED = dict(mode="managed", phase="Stopped", generation=0, models=[], error=None, external_sleep=None)
ASLEEP = dict(STOPPED, phase="Ready", generation=1, pid=301, port=8009,
              models=[{"phase": "Asleep"}], external_sleep=True)
SHA = "a" * 40


class AutoTests(unittest.TestCase):
    def test_fixtures(self):
        first, second = (auto.graph(case, "a.basalt", "a.json", "test") for case in ("G01", "G02"))
        self.assertEqual([n["class_type"] for n in first.values()],
                         ["BasaltModelLoader", "BasaltGenerate", "SaveText", "SaveText"])
        self.assertEqual(first["1"]["inputs"], dict(model="a.basalt", profile="a.json", context_length=8192,
                                                   kv_cache="int8", vision="off"))
        self.assertEqual(set(first["2"]["inputs"]), {"model", "prompt", "system_prompt", "seed", "max_tokens", "sampling_mode"})
        self.assertEqual(first["2"]["inputs"]["seed"], 11)
        self.assertEqual(second["2"]["inputs"]["seed"], 12)
        first["2"]["inputs"]["seed"] = 12
        for key in ("3", "4"):
            self.assertNotEqual(first[key]["inputs"].pop("filename_prefix"), second[key]["inputs"].pop("filename_prefix"))
        self.assertEqual(first, second)

    def test_recovery_paths_and_missing_evidence(self):
        result = dict(success=True, text_present=True, reasoning_is_string=True, cached_nodes=["1"])
        for previous, route, generation in (
            (ASLEEP, "/wake", 1),
            (dict(ASLEEP, models=[{"phase": "Unloaded"}], external_sleep=False), "/v1/load", 1),
            (dict(ASLEEP, models=[{"phase": "Unloaded"}]), "/v1/load", 2),
            (dict(STOPPED, generation=1), "/v1/load", 2),
        ):
            with self.subTest(previous=previous):
                pid = 301 if generation == 1 else 302
                state = dict(STOPPED, generation=generation)
                snap = dict(compute_observation_available=True, compute_by_session=[], processes=[],
                            memory={"vram_mib": [1]})
                data = {"operations": [
                    dict(kind="post", fields=["1", "managed", route]),
                    dict(kind="control", fields=[route, "200"]),
                    dict(kind="post", fields=["2", "managed", auto.api.CHAT]),
                    dict(kind="chat_finish", fields=["managed", "200", "0.1"]),
                    dict(kind="memory", fields=["release", GPU, "owned_vram_mib=0"]),
                    dict(kind="returned", fields=[str(generation), str(pid), "Stopped", "False"]),
                ]}
                self.assertTrue(auto.review(previous, state, data, snap, result))
                self.assertFalse(auto.review(previous, state, data, dict(snap, compute_observation_available=False), result))
                self.assertFalse(auto.review(previous, state, data, snap, dict(result, cached_nodes=["2"])))
                data["operations"].pop()
                self.assertFalse(auto.review(previous, state, data, snap, result))

    def test_staged_capture_and_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            plugin = root / "base/custom_nodes/ComfyUI-Basalt"
            plugin.parent.mkdir(parents=True)
            plugin.symlink_to(auto.ROOT)
            (root / "evidence").mkdir()
            log = root / "host.log"
            log.write_text(f"B3 acceptance Bridge SHA {SHA}\n  0.1 seconds: {plugin}\n")
            host = auto.linux.proc(os.getpid())
            auto.trial.private_json(root / "evidence/environment.json", dict(
                host=host.pid, start_ticks=host.start_ticks, default_policy="Auto", model_dev=1, model_inode=20))
            owner = auto.linux.Process(301, host.pid, 301, 301, 90, "S", host.uid, None)
            listeners = [dict(port=8218, owners=[host.pid]), dict(port=8009, owners=[301])]
            args = SimpleNamespace(host_pid=host.pid, run=root, port=8218, model="a.basalt", profile="default",
                                   case="G01", expected_sha=SHA, comfy_root=root, timeout=5, confirm_g01=False)
            jobs = {}

            def call(port, path, request=None):
                if path.startswith("/history/"):
                    return 200, jobs
                self.assertEqual(path, "/prompt")
                n = len(jobs) * 3
                seed = request["prompt"]["2"]["inputs"]["seed"]
                route = "/wake" if n else "/v1/load"
                with log.open("a") as stream:
                    stream.write(f"""private prompt secret
Managed Auto eviction estimated_bytes=11 ram_available_bytes=50 vram_free_mib=12
Managed Auto prepare gpu={GPU} vram_free_mib=60 ram_available_mib=80 waking={bool(n)}
Managed Auto configuration generation=1 model_dev=1 model_inode=20 gpu=0 context=8192 kv=int8
Managed Vision generation=1 mode=off
Basalt POST seq={n+1} mode=managed route={route}
Managed Auto control route={route} http=200
Basalt POST seq={n+2} mode=managed route=/v1/chat/completions
Basalt chat input seq={n+2} seed={seed} images=0 bytes=52
Basalt chat finish mode=managed http=200 elapsed_s=0.115
Basalt POST seq={n+3} mode=managed route=/sleep
Managed Auto sleep requires reconciliation (unreachable).
managed Ready generation=1 pid=301 port=8009 models=[('Asleep', True, False)] external_sleep=True
Managed Auto release gpu={GPU} owned_vram_mib=0 vram_free_mib=61
Managed Auto returned generation=1 pid=301 model=Asleep external_sleep=True
""")
                jobs[request["prompt_id"]] = dict(status={"status_str": "success"},
                    outputs={"3": {"text": ["private text"]}, "4": {"text": ["private reasoning"]}})
                return 200, {"prompt_id": request["prompt_id"]}

            def gpu(query, fields):
                if query == "compute-apps":
                    return [dict(pid="99999", gpu_uuid=GPU, used_gpu_memory="99")]
                return [{"uuid": GPU, "memory.free": "61"}]

            with (patch.object(auto.b3, "approved_checkout", return_value=SHA),
                  patch.object(Path, "samefile", return_value=True),
                  patch.object(auto.linux, "processes", return_value=[host, owner]),
                  patch.object(auto.linux, "same", return_value=True),
                  patch.object(auto.linux, "owned_listeners", return_value=listeners),
                  patch.object(auto.api, "call", side_effect=call),
                  patch.object(auto.evidence, "gpu_rows", side_effect=gpu),
                  patch.object(auto, "status", side_effect=lambda h: ASLEEP if jobs else STOPPED)):
                self.assertEqual(auto.run(args), 0)
                self.assertEqual(len(jobs), 1)
                args.case = "G02"
                with self.assertRaisesRegex(SystemExit, "verified G01"):
                    auto.run(args)
                args.confirm_g01 = True
                first = root / "evidence/G01/summary.json"
                summary = json.loads(first.read_text())
                first.write_text(json.dumps(dict(summary, reviewable=False)))
                with self.assertRaisesRegex(SystemExit, "verified G01"):
                    auto.run(args)
                first.write_text(json.dumps(summary))
                with patch.object(auto, "status", return_value=dict(ASLEEP, pid=302)):
                    with self.assertRaisesRegex(SystemExit, "verified G01"):
                        auto.run(args)
                self.assertEqual(auto.run(args), 0)
                with self.assertRaises(SystemExit):
                    auto.run(args)
                self.assertEqual(len(jobs), 2)
            for path in (root / "evidence").rglob("*.*"):
                self.assertNotIn("private", path.read_text())
                self.assertNotIn("planet", path.read_text())
                self.assertNotIn('"pid": "99999"', path.read_text())
            summary = json.loads((root / "evidence/G02/summary.json").read_text())
            self.assertEqual(summary["min_free_mib"], {GPU: 61})
            self.assertTrue({"eviction", "prepare", "vision", "state", "reconcile"} <= {r["kind"] for r in summary["events"]})
