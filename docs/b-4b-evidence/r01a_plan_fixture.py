"""R01A design fixture. Neither loads models nor runs the native CLI."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


GIB = 1024 ** 3


class AdmissionExamples(unittest.TestCase):
    def test_numeric_review_cases(self):
        # GiB, synthetic text-only plan. Background usage is already reflected in free.
        used, reserve, plan_free, host_total, native, floor = 9, 1, 11, 5, 2, 8

        def admissible(*, free, ram, same_scope=True, owned_released=True, verdict="ram",
                       reclaimed=0, cold=(0, 0), saved=0, warm=(0, 0)):
            # Test the proposed byte-budget comparisons, not the production Runtime.
            return (same_scope and owned_released and verdict in ("fits", "ram") and reclaimed == 0
                    and used + reserve <= plan_free <= free
                    and free >= max(cold[0], warm[0], saved)
                    and ram >= floor + max(host_total, native, cold[1], warm[1]))

        cases = [
            ("background allocated, real free sufficient", dict(free=12, ram=13), True),
            ("stale, even though used plus reserve still fits", dict(free=10, ram=14), False),
            ("physical VRAM short", dict(free=9, ram=15), False),
            ("RAM floor after estimated use", dict(free=12, ram=12), False),
            ("unknown scope or changed effective settings", dict(free=12, ram=13, same_scope=False), False),
            ("owned GPU state not released", dict(free=12, ram=13, owned_released=False), False),
            ("explicit no even with capacity", dict(free=12, ram=13, verdict="no"), False),
            ("null cannot authorize this path", dict(free=12, ram=13, verdict=None), False),
            ("hypothetical reclaim", dict(free=12, ram=13, reclaimed=1), False),
            ("cold budget outranks plan and warm history", dict(free=12, ram=14, cold=(13, 7),
                                                               warm=(11, 2), saved=11), False),
            ("saved Wake state outranks a cold plan", dict(free=12, ram=16, cold=(11, 5), saved=13), False),
            ("confirmed headroom with saved Wake and cold", dict(free=14, ram=16, cold=(11, 7),
                                                               warm=(12, 2), saved=13), True),
        ]
        for title, values, expected in cases:
            with self.subTest(title=title):
                self.assertIs(admissible(**values), expected)


class RegistrationExamples(unittest.TestCase):
    def test_registration_discards_memory_and_uses_different_flags(self):
        from serve import server
        from serve.config import build_parser, model_settings
        from serve.engine import modelfile, vision

        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            path = root / "fixture.basalt"
            path.touch()
            config = root / "server.json"
            config.write_text(json.dumps({"version": 2, "models": [{
                "model": str(path), "alias": "fixture", "gpu": "1", "max-context": 8192,
                "kv": "int8", "vision": "dynamic", "ram-reserve-mib": 2048,
            }]}))
            config.chmod(0o600)
            args, used, file_words, cli_words = model_settings(build_parser(), [
                "--config", str(config), "--engine-bin", "/fixture/basalt", "--lazy",
            ])[0]
            metadata = {"gguf_kv": {"general.architecture": "qwen4exp"}}
            pack = SimpleNamespace(path=path, sections={"vision/mmproj", "tokenizer/vocab.json"},
                                   read=lambda name: json.dumps(metadata).encode() if name == "meta" else b"[]")
            common = {"devices": "GPU-11111111-1111-1111-1111-111111111111", "cards": [{"smi": 1}],
                      "spec": 3, "error": ""}
            for memory in ({"verdict": "fits"}, {"verdict": "no", "why": "synthetic shortage"}, None):
                with self.subTest(memory=memory):
                    response = common | {"memory": memory}
                    with (patch.object(vision.subprocess, "run",
                                       return_value=subprocess.CompletedProcess([], 0, json.dumps(response), "")) as run,
                          patch.object(modelfile, "ModelFile", return_value=pack),
                          patch.object(modelfile, "cache_dir", return_value=root / "cache")):
                        plan = server.plan_of(args, file_words, cli_words)
                        self.assertEqual(plan, response)
                        cfg = server.check_model(args, file_words, cli_words, used, None, plan)
                    command = run.call_args.args[0]
                    for flag, value in (("--max-context", "8192"), ("--kv", "int8"),
                                        ("--ram-reserve-mib", "2048"), ("--gpu", "1")):
                        self.assertEqual(command[command.index(flag) + 1], value)
                    self.assertIn("--gpu-plan", command)
                    self.assertEqual(run.call_args.kwargs["timeout"], 60)
                    self.assertNotIn("--serve", command)
                    self.assertNotIn("--vision", command)
                    self.assertNotIn("--plan-reclaim-mib", command)
                    self.assertEqual(cfg["args"][-2:], ["--gpu", "0"])
                    self.assertIn("--vision", cfg["args"])
                    self.assertEqual(server.child_env(cfg)["CUDA_VISIBLE_DEVICES"], common["devices"])
                    self.assertEqual(cfg["vision"]["mode"], "dynamic")
                    self.assertNotIn("memory", cfg)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(sys.argv.pop(1)).resolve()))
    unittest.main(verbosity=2)
